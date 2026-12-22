"""Sci-fi mode, and how music behaves once it's been asked for."""
import asyncio
import pytest
import json
from datetime import datetime
from types import SimpleNamespace

from buddy import mac
from buddy.brain import Conversation
from buddy.config import Settings
from buddy.mouth import Mouth
from buddy.scifi import Jobs, Lookout

from test_llm_brain import make_brain
from test_music import Board, player, tone


def say(brain, text, conv=None, **ctx):
    return asyncio.run(brain.handle(text, conv or Conversation(), ctx or None))


def test_it_is_off_until_asked_for_and_stays_as_left(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    assert settings["sci_fi"] is False
    r = say(brain, "hey buddy, turn sci-fi mode on")
    assert r.text == "Sci-fi mode on." and settings["sci_fi"] is True
    assert Settings(settings.data_dir)["sci_fi"] is True  # still on after a restart
    r = say(brain, "sci fi mode off")  # "off" here isn't "go to sleep"
    assert r.text == "Sci-fi mode off." and r.intent == "scifi" and settings["sci_fi"] is False
    assert not any(a["type"] == "sleep" for a in r.actions)


def test_its_tools_only_show_while_it_is_on(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    for on in (False, True):
        settings.update({"sci_fi": on})
        claude.requests.clear()
        say(brain, "could you tell me something interesting about octopuses")
        names = {t.get("name") for t in claude.requests[0].get("tools", [])}
        assert ({"in_background", "plan_day", "mac"} <= names) is on


def test_mac_things_are_checked_and_never_run_through_a_shell():
    ran = []

    async def fake(args):
        ran.append(args)
        return 0, "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t62%; discharging; 3:10 remaining"

    def do(*a):
        return asyncio.run(mac.do(*a, runner=fake))

    assert do("open_app", "Safari") == "I can't do that on the Mac yet." and not ran  # websites, not apps
    assert do("volume", "", 250) == "Mac volume 100."
    assert do("battery") == "The Mac's on 62 percent, discharging."
    assert do("open_website", "bbc.co.uk") == "It's up on your Mac." and ran[-1][-1] == "https://bbc.co.uk"
    before = len(ran)
    for bad in (("open_website", "file:///etc/passwd"),
                ("shut_down",)):
        do(*bad)
    assert len(ran) == before


def test_a_long_job_is_said_when_it_is_ready(settings, apis, claude):
    async def go():
        brain = make_brain(settings, apis, claude)
        said, gate = [], asyncio.Event()

        async def later(text, listen):
            said.append((text, listen))

        async def chat(messages, **kw):
            await gate.wait()
            return SimpleNamespace(content="**Octopuses** have three hearts.", tool_calls=[])

        brain.say_later, brain.llm.chat = later, chat
        jobs = Jobs(brain)
        assert jobs.start("the octopus facts", "find out about octopuses", ask="Want more?")
        assert jobs.start("another", "x") and not jobs.start("a third", "x")  # two at once, no more
        assert "octopus facts" in jobs.status() and not said  # they're free to carry on
        gate.set()
        await asyncio.sleep(0.05)
        assert ("I've done the octopus facts. Octopuses have three hearts. Want more?", True) in said
    asyncio.run(go())


def test_it_speaks_up_about_rain_once_and_only_when_on(settings):
    async def go():
        spoke = []

        async def announce(s, text, *a, **kw):
            spoke.append(text)

        async def fetch():
            return {"current": {"precipitation": 0}, "hourly": {
                "time": ["2026-12-14T15:00"], "precipitation_probability": [80], "precipitation": [1.2]}}

        hub = SimpleNamespace(
            settings=settings, awake=True, announce=announce, record=lambda *a, **k: None, sessions={},
            devices=lambda: ["desk"], weather=SimpleNamespace(fetch=fetch), brain=None,
            alarms=SimpleNamespace(upcoming=lambda *a, **k: []),
            _soon=lambda c: asyncio.get_running_loop().create_task(c))
        look, now = Lookout(hub), datetime(2026, 12, 14, 14, 5)
        await look.tick(now)
        assert not spoke  # off
        settings.update({"sci_fi": True})
        await look.tick(datetime(2026, 12, 14, 7, 0))
        assert not spoke  # too early in the day
        await look.tick(now)
        await look.tick(now)
        await asyncio.sleep(0)
        assert spoke == ["Heads up, rain's likely from about 3 o'clock."]
        assert json.loads(look.path.read_text()) == {"rain": "2026-12-14"}
    asyncio.run(go())


def test_after_music_it_gets_on_with_it_and_only_pause_keeps_listening(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.music = p = player(settings, Board())
    tone(p.library.folder / "Jazz/one.wav", 0.5)
    tone(p.library.folder / "Jazz/two.wav", 0.5)
    asyncio.run(p.scan())
    settings.update({"follow_up": "always"})
    conv = Conversation()
    for said in ("play jazz", "skip", "go back a song", "skip 2 minutes", "loop this"):
        assert not say(brain, said, conv).follow_up, said
    assert say(brain, "pause", conv).follow_up  # "play" comes next


def test_no_wake_noise_over_music(settings):
    played = []

    async def play_sound(name):
        played.append(name)

    for on, count in ((True, 0), (False, 1)):
        me = SimpleNamespace(evening_quiet=lambda: False, play_sound=play_sound,
                             hub=SimpleNamespace(music=SimpleNamespace(active=on)))
        me.music_on = lambda me=me: Mouth.music_on(me)
        played.clear()
        asyncio.run(Mouth.wake_sound(me))
        asyncio.run(Mouth.earcon(me, "nospeech"))
        assert len(played) == 2 * count


def test_the_music_drops_straight_away_when_you_talk(settings):
    async def go():
        board = Board()
        p = player(settings, board)
        tone(p.library.folder / "long.wav", 20)
        await p.scan()
        await p.play("long")
        pump = asyncio.create_task(p._pump())
        await asyncio.sleep(1.4)
        board.state, n = "listening", len(board.sent)
        await asyncio.sleep(0.25)
        assert len(board.sent) > n and board.sent[-1]["type"] == "audio_start"  # restarted, quieter
        pump.cancel()
    asyncio.run(go())


def test_a_misheard_or_politely_put_playlist_still_plays(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.music = p = player(settings, Board())
    for name in ("Epic/hollow", "Epic/company", "Jazz/one"):
        tone(p.library.folder / f"{name}.wav", 0.3)
    asyncio.run(p.scan())
    for said in ("I want you to play the playlist called Epic.", "play ethic", "play the epic playlist"):
        p._set([])
        say(brain, said)
        assert len(p.queue) == 2 and "Epic" in p.queue[0].path, said
    assert not claude.requests  # no need to think about any of them


def test_saying_it_played_something_is_not_enough(settings, apis, claude):
    from fakes import claude_message, claude_text, claude_tool
    brain = make_brain(settings, apis, claude)
    brain.music = p = player(settings, Board())
    tone(p.library.folder / "Epic/hollow.wav", 30)
    asyncio.run(p.scan())
    claude.script = [claude_message(claude_text("Playing your jazz now.")),
                     claude_message(claude_tool("music", {"action": "play", "query": "epic"}))]
    say(brain, "something from the epic playlist would be lovely right now")
    assert p.queue and len(claude.requests) == 2


def test_talking_over_it_works_in_sci_fi_mode_only_for_a_voice_it_knows(settings):
    from buddy.hub import Session
    me = SimpleNamespace(hub=SimpleNamespace(settings=settings, voiceid=SimpleNamespace(people=["someone"])),
                         barge_buf=[], barge_voiced=0.0, barge_checking=False)
    block = [0] * 1600
    for on, kept in ((False, 0), (True, 1)):
        settings.update({"sci_fi": on})
        me.barge_buf.clear()
        Session._barge_listen(me, block, [0.1])
        assert len(me.barge_buf) == kept
    me.hub.voiceid.people = []  # no saved voice: its own voice must never stop it
    me.barge_buf.clear()
    Session._barge_listen(me, block, [0.9])
    assert not me.barge_buf


def test_texting_is_off_and_buddy_is_not_told_it_could(settings, apis, claude):
    from buddy.config import DEFAULTS
    from buddy.contacts import ContactBook
    assert DEFAULTS["texting_on"] is False
    settings.update({"texting_on": False})
    brain = make_brain(settings, apis, claude)
    brain.contacts = ContactBook(settings.data_dir / "contacts.json")
    brain.contacts.upsert({"name": "Sam", "phone": "07700900123", "email": "sam@example.com"})
    say(brain, "text Sam hello there")  # no quick way in either
    body = claude.requests[-1]
    tool = next(t for t in body["tools"] if t["name"] == "contact_someone")
    assert tool["input_schema"]["properties"]["how"]["enum"] == ["email", "call"]
    from tests.fakes import told
    words = told(body) + tool["description"]
    assert "email or call" in words and "text or call" not in words and "text or phone" not in words
    said, _, _ = asyncio.run(brain._contact({"how": "text", "who": "Sam", "message": "hi"}, Conversation()))
    assert said.startswith("error: you can't send that")


@pytest.mark.parametrize("said", ["turn the music off", "switch the song off", "can you stop the music for me",
                                  "I'm fine thanks. Turn the music off.", "actually pause the music", "stop playing"])
def test_any_way_of_saying_stop_the_music_is_done_at_once(said):
    from datetime import datetime
    from buddy import intents
    said = intents.strip_wake(said)
    found = intents.match(said, datetime.now())
    assert found.name == "music" and found.args == {"action": "pause"} and intents.instant("music", said)


@pytest.mark.parametrize("said", ["don't stop the music", "stop the music in ten minutes", "why did you stop the music",
                                  "play music and turn off the lights"])
def test_and_these_are_not_that(said):
    from buddy import intents
    assert not intents.stops_music(said)


class Frame:
    def __init__(self, page):
        self.page = page

    async def evaluate(self, script):
        from buddy import webaudio
        self.page.ran.append(script)
        if script == webaudio.FIND_JS:
            return {"playing": bool(self.page.playing), "src": self.page.playing, "list": self.page.links}
        return None


class Page:
    def __init__(self, playing="", links=()):
        self.playing, self.links, self.ran, self.frames = playing, list(links), [], [Frame(self)]

    def is_closed(self):
        return False


def heard(page, music):
    from buddy import webaudio
    return asyncio.run(webaudio.play(SimpleNamespace(page=page), music, title="the episode", wait_s=0))


def test_a_web_pages_sound_goes_to_buddys_speaker_or_stays_in_the_browser(settings):
    from buddy import webaudio
    asked = []

    async def play_url(url, title):
        asked.append(url)
        return f"Playing {title} on Buddy's speaker."

    music = SimpleNamespace(play_url=play_url)
    said, in_page = heard(Page(links=["https://x.test/about", "https://x.test/ep1.mp3?t=1"]), music)
    assert asked == ["https://x.test/ep1.mp3?t=1"] and not in_page and "Buddy's speaker" in said
    inside = Page(playing="blob:https://video.test/abc", links=["https://x.test/other.mp3"])
    said, in_page = heard(inside, music)
    assert in_page and "Mac" in said and len(asked) == 1  # not some other file off the page
    said, in_page = heard(Page(links=["file:///etc/passwd.mp3"]), music)
    assert not in_page and said.startswith("That didn't work") and len(asked) == 1
    asyncio.run(webaudio.pause(inside))
    assert inside.ran[-1] == webaudio.PAUSE_JS


def test_stopping_the_music_stops_a_web_page_too(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    hushed = []
    brain.music = player(settings, Board())
    brain.online = SimpleNamespace(hush=lambda: hushed.append(True), busy=False, waiting=None)
    say(brain, "turn the music off")
    assert hushed


def test_a_sound_on_the_web_is_decoded_but_can_never_reach_a_file(settings, tmp_path):
    import functools
    import http.server
    import threading

    from buddy.music import Decoder
    tone(tmp_path / "a.wav", 2)
    (tmp_path / "sly.m3u8").write_text(f"#EXTM3U\n#EXTINF:2,\nfile://{tmp_path}/a.wav\n#EXT-X-ENDLIST\n")

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        d = Decoder(f"{base}/a.wav", 16000)
        assert d.read()
        d.close()
        with pytest.raises(Exception):
            Decoder(f"{base}/sly.m3u8", 16000).read()
        p = player(settings, Board())
        assert "Buddy's speaker" in asyncio.run(p.play_url(f"{base}/a.wav", "the news"))
        assert p.now.spoken() == "the news" and p.active
        assert asyncio.run(p.play_url("file:///etc/hosts", "no")).startswith("error:")
    finally:
        server.shutdown()


@pytest.mark.parametrize("heard, cuts", [("", False), ("um", False), ("the capital of France", False),
                                         ("of France is Paris", False), ("stop", True), ("hang on what about Spain", True)])
def test_only_real_new_words_cut_it_off(settings, heard, cuts):
    from buddy.hub import Session
    done = []

    async def who_spoke(audio):
        return {"name": "someone", "score": 0.9}

    async def transcribe(audio, prompt, speech_s):
        return heard

    async def act(*a, **k):
        done.append(1)
    me = SimpleNamespace(hub=SimpleNamespace(settings=settings, who_spoke=who_spoke, record=lambda *a, **k: None,
                                             stt=SimpleNamespace(transcribe=transcribe)),
                         id="x", state="speaking", barge_checking=True, barge_voiced=1.0,
                         speaking_text="The capital of France is Paris.", stop_speaking=act, start_listening=act)
    asyncio.run(Session._barge_check(me, [0] * 16000))
    assert bool(done) is cuts
