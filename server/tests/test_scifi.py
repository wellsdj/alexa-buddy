"""Sci-fi mode, and how music behaves once it's been asked for."""
import asyncio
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

    assert do("open_app", "Safari") == "Opening Safari." and ran[-1] == ["/usr/bin/open", "-a", "Safari"]
    assert do("volume", "", 250) == "Mac volume 100."
    assert do("battery") == "The Mac's on 62 percent, discharging."
    assert do("open_website", "bbc.co.uk") == "It's up on your Mac." and ran[-1][-1] == "https://bbc.co.uk"
    before = len(ran)
    for bad in (("open_app", "-n"), ("open_app", "x; rm -rf ~"), ("open_website", "file:///etc/passwd"),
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
