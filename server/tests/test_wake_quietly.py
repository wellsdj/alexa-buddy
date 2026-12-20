"""Dec 2026: Buddy kept "turning on and off with that annoying noise", answered stray words and sentences meant for
someone else, answered a sentence that was only *about* "hey buddy", and asked "shall I save that?" instead of saving.

Now: the wake noise only when it's sure; unsure = listen quietly and let the words decide; no noise when it listens
for a reply after speaking; what's said then is checked, and talk that isn't for Buddy is ignored."""
import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from buddy.listening import ContextJudge
from buddy.wakeword import WakeEvent
from tests.test_quiet_wake import setup


class FakeLLM:
    def __init__(self, answers):
        self.answers = list(answers)
        self.asked = []

    def ready(self):
        return True

    async def chat(self, msgs, **kw):
        self.asked.append(msgs[-1]["content"])
        return SimpleNamespace(content=self.answers.pop(0))


def noises(s):
    """Records the wake noise (the sound clip Buddy plays when it's sure it heard "hey buddy")."""
    played = []

    async def wake_sound():
        played.append("wake")
    s.wake_sound = wake_sound
    return played


def wake(hub, s, score, quiet=True):
    s.hands_free = True
    s._quiet_before = lambda: quiet

    async def run():
        await s._on_audio(np.zeros(1920, np.int16), WakeEvent(score, True), [0.1])
        await asyncio.sleep(0.05)
    asyncio.run(run())


def test_a_sure_hey_buddy_plays_the_noise(settings):
    hub, s, ws, spoken = setup(settings, "")
    played = noises(s)
    wake(hub, s, 0.95)
    assert s.state == "listening" and not s.silent and played == ["wake"]


def test_an_unsure_hey_buddy_listens_quietly(settings):
    hub, s, ws, spoken = setup(settings, "")
    played = noises(s)
    wake(hub, s, 0.6)
    assert s.state == "listening" and s.silent == "wake"
    assert not played and "listening" not in [m.get("state") for m in ws.sent]  # no noise, no light


def test_unsure_and_not_for_buddy_stays_quiet(settings):
    hub, s, ws, spoken = setup(settings, "I was just saying to my mum about tea")
    played = noises(s)
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 2.0, silent="wake"))
    assert s.state == "idle" and not spoken and not played
    assert any(e["event"] == "wake_rejected" for e in hub.log)


def test_unsure_but_it_was_a_question_makes_the_noise_once_then_answers(settings):
    # Was "answers without a noise"; Dec 2026: most evening wakes were unsure, so there was never any noise.
    hub, s, ws, spoken = setup(settings, "Hey buddy, what time is it?")
    played = noises(s)
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, silent="wake"))
    assert spoken and played == ["wake"]


def test_no_noise_when_it_listens_for_a_reply_after_speaking(settings):
    src = (__import__("pathlib").Path(__file__).parents[1] / "buddy" / "hub.py").read_text()
    assert "start_listening(earcon=True, no_speech_s=8.0, ignore_s=0.35)" not in src
    assert "start_listening(earcon=True, no_speech_s=5.0)" not in src


@pytest.mark.real_for_buddy_check
def test_talking_to_someone_else_after_buddy_spoke_is_ignored(settings):
    hub, s, ws, spoken = setup(settings, "Mum, have you seen my charger?")
    hub.judge.llm = FakeLLM(['{"for_buddy": false}'])
    hub.conv.last_reply = "Yes, G30 and H30 are connected."
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, follow_up="after"))
    assert not spoken and s.state == "idle"
    assert "Yes, G30 and H30" in hub.judge.llm.asked[0]  # it judged with what Buddy had just said


@pytest.mark.real_for_buddy_check
def test_a_real_follow_up_is_answered(settings):
    hub, s, ws, spoken = setup(settings, "And what time is it?")
    hub.judge.llm = FakeLLM(['{"for_buddy": true}'])
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, follow_up="after"))
    assert spoken


@pytest.mark.real_for_buddy_check
def test_talking_about_hey_buddy_mid_sentence_is_not_for_buddy(settings):
    # What actually happened: this got "It sounds like you're describing how I should wake up".
    said = ("Make it so it only plays that noise if it's really sure I said hey buddy. If it isn't, then it just "
            "stays quiet and sees if I'm talking to it.")
    j = ContextJudge(settings, FakeLLM(['{"for_buddy": false}']))
    assert not asyncio.run(j.is_for_buddy(said, mentioned=True))
    assert j.last_how == "checked: hey buddy mid-sentence"


def test_hey_buddy_near_the_start_still_counts_without_a_check(settings):
    j = ContextJudge(settings)
    assert asyncio.run(j.is_for_buddy("Right, hey buddy, what's the weather?", mentioned=True))


def test_preferences_are_saved_without_asking():
    from buddy import brain
    src = (__import__("pathlib").Path(brain.__file__)).read_text()
    assert "never ask \"shall I save that?\"" in src


@pytest.mark.real_for_buddy_check
def test_hey_buddy_to_a_friend_is_not_answered(settings):
    """Dec 2026: "Hey buddy. Oh my god, you went to Barcelona?" (to a friend) got "I haven't been to Barcelona"."""
    hub, s, ws, spoken = setup(settings, "Hey buddy. Oh my god, you went to Barcelona? That's crazy. So cheap.")
    hub.judge.llm = FakeLLM(['{"for_buddy": false}'])
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5))
    assert not spoken and s.state == "idle"
    assert not any("Barcelona" in m["content"] for m in hub.conv.history)  # taken back out of the conversation
    assert any(e["event"] == "heard" and e["for_buddy"] is False for e in hub.log)


@pytest.mark.real_for_buddy_check
def test_a_comment_on_how_buddy_answered_is_answered(settings):
    """Dec 2026: "Maybe a bit less, like, oh my god..." (about Buddy's hello) was thrown away as not for it."""
    hub, s, ws, spoken = setup(settings, "Maybe a bit less, like, oh my god, I haven't seen you in ages, just a hi.")
    hub.judge.llm = FakeLLM(['{"for_buddy": true}'])
    hub.conv.last_reply = "Hi, Wells! Good to hear from you again."
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, follow_up="after"))
    assert spoken


def test_a_short_hey_buddy_question_is_not_checked(settings):
    hub, s, ws, spoken = setup(settings, "Hey buddy, what time is it?")
    assert hub._start_judge("Hey buddy, what time is it?", follow_up=False) is None


def test_the_check_uses_sonnet_and_knows_about_friends_called_buddy(settings):
    from buddy.claude import ClaudeLLM
    from buddy.listening import ADDRESSED_PROMPT
    assert ClaudeLLM(settings).model("judge") == "claude-sonnet-5-5"
    assert "Barcelona" in ADDRESSED_PROMPT and "a bit less excited" in ADDRESSED_PROMPT


@pytest.mark.real_for_buddy_check
def test_talk_to_mum_after_buddy_asks_something_is_checked(settings):
    """Dec 2026: after "What time should I set it for?", "Okay. I know" and "What's up?" (said to their mum) were
    both answered: anything after a question was taken as the answer, unchecked. Now only a plain answer skips the
    check, and what was overheard is kept so Buddy knows someone else is there."""
    hub, s, ws, spoken = setup(settings, "Okay. I know")
    hub.judge.llm = FakeLLM(['{"for_buddy": false}'])
    hub.conv.add("user", "can you set an alarm every day? Bad, are you dog walking today? Yes, I am.")
    hub.conv.add("assistant", "What time should I set it for?")
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, follow_up="after"))
    assert not spoken and s.state == "idle"
    assert [said for _, said in hub.brain.overheard] == ["Okay. I know"]
    # A plain answer to the question still needs no check.
    from buddy.listening import looks_like_answer
    assert looks_like_answer("Half seven.") and looks_like_answer("Yes please")
    assert not looks_like_answer("What's up?") and not looks_like_answer("Okay. I know")


def test_buddy_knows_someone_else_is_there_when_asked(settings, apis, claude):
    """Then "Sorry, I was speaking to my mum, did you notice?" got "I did wonder... I'll leave you to it"."""
    from buddy.brain import Conversation
    from tests.fakes import claude_message, claude_text
    from tests.test_llm_brain import make_brain, run
    brain = make_brain(settings, apis, claude)
    brain.overhear("What's up?")
    claude.script = [claude_message(claude_text("Yes, I heard you chatting. What time for that daily alarm?"))]
    run(brain.handle("Sorry, I was speaking to my mum, did you notice that?", Conversation()))
    system = " ".join(b["text"] for b in claude.requests[0]["system"])
    assert "Someone else is with them" in system and '"What\'s up?"' in system
    assert "Don't say you'll leave them to it" in system
    assert "Watch for another person in the room" in __import__("buddy.listening").listening.ADDRESSED_PROMPT


def test_one_sec_only_for_a_long_wait(settings, monkeypatch):
    """Dec 2026: "it says one sec way too much". At half a second it came before almost every answer; now it's for
    real waits (3 seconds) only."""
    from buddy import hub as hub_mod
    from buddy.brain import Reply
    source = open(hub_mod.__file__).read()  # (conftest gives the other tests a much longer wait)
    assert "\nSTILL_WORKING_AFTER_S = 3.0\n" in source
    monkeypatch.setattr(hub_mod, "STILL_WORKING_AFTER_S", 0.5)
    for delay, expect in ((0.1, False), (0.9, True)):
        hub, s, ws, spoken = setup(settings, "")
        said = []

        async def interim(text):
            said.append(text)
        s.interim = interim

        async def handle(text, conv, ctx, _d=delay):
            await asyncio.sleep(_d)
            return Reply("Paris.", intent="llm")
        hub.brain.handle = handle
        hub._can_stream = lambda *a, **k: False
        asyncio.run(hub.respond(s, "what's the capital of France"))
        assert bool(said) == expect and (not said or said[0].startswith(("Hmm", "Let me think"))), (delay, said)


def test_a_clear_hey_buddy_in_a_noisy_room_still_makes_the_noise(settings):
    """Dec 2026: in the evening (TV on, people talking) Buddy answered but never made its wake noise."""
    hub, s, ws, spoken = setup(settings, "")
    played = noises(s)
    wake(hub, s, 0.95, quiet=False)
    assert s.state == "listening" and played == ["wake"]
    hub, s, ws, spoken = setup(settings, "")
    played = noises(s)
    wake(hub, s, 0.6, quiet=False)  # not sure: still no noise
    assert not played


def test_one_sec_joins_the_answer_being_spoken_instead_of_talking_over_it(settings):
    """Dec 2026: "one sec" was played on its own while the streamed answer started, so the two overlapped and
    Buddy cut itself off and jumped about. Now it goes into the same run of speech, in order."""
    hub, s, ws, spoken = setup(settings, "")
    added, own = [], []

    class Stream:
        ended = False

        def add_text(self, text):
            added.append(text)

    async def _speak(text, then_listen, after="idle"):
        own.append(text)
    s._speak = _speak
    s.live_stream = Stream()

    async def go():
        await s.interim("One sec.")
        await asyncio.sleep(0.02)
        s.live_stream = None
        await s.interim("Hmm.")
        await asyncio.sleep(0.02)
    asyncio.run(go())
    assert added == ["One sec."] and own == ["Hmm."]


def test_the_little_word_fits_what_was_said():
    from buddy.hub import heard_you
    assert heard_you("Why is the sky blue?").startswith(("Hmm", "Let me think"))
    assert heard_you("Hey buddy, can you check the tennis courts").startswith(("Okay", "Sure"))


@pytest.mark.real_for_buddy_check
def test_ignored_twice_running_it_asks_and_a_yes_gets_the_answer(settings, apis, claude):
    """Dec 2026: "I'm going to call you in a minute, remember?" was ignored three times. The second time in a row
    Buddy now asks "are you talking to me?", and a yes answers what was said."""
    from buddy.brain import Conversation
    from tests.fakes import claude_message, claude_text
    from tests.test_llm_brain import make_brain, run
    hub, s, ws, spoken = setup(settings, "Hey buddy, you're gonna call me in a minute, okay? Remember?")
    hub.judge.llm = FakeLLM(['{"for_buddy": false}'])
    hub.brain.overhear("amazing. I'm going to call you in a minute, remember?")
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5))
    assert len(spoken) == 1 and "talking to me" in spoken[0]
    assert hub.conv.pending == {"intent": "for_me", "text": "you're gonna call me in a minute, okay? Remember?"}
    brain = make_brain(settings, apis, claude)
    conv = Conversation(pending=dict(hub.conv.pending))
    claude.script = [claude_message(claude_text("Got it, I'll call you in a minute."))]
    assert run(brain.handle("Yes.", conv)).text == "Got it, I'll call you in a minute."
    assert "gonna call me in a minute" in str(claude.requests[0]["messages"][-1])
    conv = Conversation(pending=dict(hub.conv.pending))
    assert run(brain.handle("No.", conv)).intent == "for_me" and len(claude.requests) == 1


# ---------- "was that said to Buddy?" runs on Groq (free), Claude only when Groq can't (their call, 20 Dec 2026) ----------
class FakeGroq:
    def __init__(self, answer='{"for_buddy": false}', ok=True):
        self.answer, self.ok, self.asked = answer, ok, []

    def ready(self):
        return self.ok

    async def small(self, system, prompt, **kw):
        self.asked.append(prompt)
        if self.answer is None:
            from buddy.llm import LLMError
            raise LLMError("Groq rate limit")
        return self.answer


SAID_ABOUT = "Make it so it only plays that noise if it's really sure I said hey buddy."


@pytest.mark.real_for_buddy_check
def test_the_for_buddy_check_uses_groq_not_claude(settings):
    j = ContextJudge(settings, FakeLLM([]))  # Claude would fail the test if asked (no answers)
    j.groq = FakeGroq('{"for_buddy": false}')
    assert not asyncio.run(j.is_for_buddy(SAID_ABOUT, mentioned=True))
    assert j.groq.asked and SAID_ABOUT in j.groq.asked[0] and j.llm.asked == []


@pytest.mark.real_for_buddy_check
def test_claude_does_the_check_only_when_groq_cant(settings):
    for groq in (FakeGroq(ok=False), FakeGroq(answer=None), FakeGroq(answer="no idea")):
        j = ContextJudge(settings, FakeLLM(['{"for_buddy": true}']))
        j.groq = groq
        assert asyncio.run(j.addressed("what's the time?")) is True
        assert len(j.llm.asked) == 1


@pytest.mark.real_for_buddy_check
def test_the_check_can_be_put_back_on_claude(settings):
    settings.update({"judge_on_groq": False})
    j = ContextJudge(settings, FakeLLM(['{"for_buddy": true}']))
    j.groq = FakeGroq()
    assert asyncio.run(j.addressed("what's the time?")) is True
    assert j.groq.asked == [] and len(j.llm.asked) == 1


def test_the_hub_gives_the_check_groq(settings):
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    assert hub.judge.groq is hub.groq
