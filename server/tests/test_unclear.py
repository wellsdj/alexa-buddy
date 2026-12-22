"""22 Dec 2026: a word heard wrong is guessed when the sentence makes it plain, and asked about when it doesn't. Never made up."""
import asyncio
from datetime import datetime

import pytest

from buddy import intents, stt, unclear
from buddy.brain import Conversation
from tests.test_claude import make_brain

NOW = datetime(2026, 12, 22, 18, 0)


def run(c):
    return asyncio.run(c)


# ---------- guessing what's plain ----------
@pytest.mark.parametrize("heard,meant", [
    ("Set an alarm for heaven thirty.", "Set an alarm for seven thirty."),
    ("Set an alarm for ate o'clock.", "Set an alarm for eight o'clock."),
    ("Set an alarm for 7.30 tomorrow.", "Set an alarm for 7:30 tomorrow."),
    ("Wake me up at 5-7 every school day.", "Wake me up at 5 to 7 every school day."),
    # and these stay as they are
    ("Set a timer for 5-7 minutes.", "Set a timer for 5-7 minutes."), ("Set a timer for 1.30 minutes.", "Set a timer for 1.30 minutes."),
    ("I ate at tan.", "I ate at tan."), ("What's 7.30 plus 2?", "What's 7.30 plus 2?"),
    ("Remind me to pay for tree surgery at 6.", "Remind me to pay for tree surgery at 6.")])
def test_slips_that_can_only_mean_one_thing(heard, meant):
    assert unclear.mend(heard) == meant


def test_half_past_written_with_a_dot_is_not_the_hour():
    """The ears write "seven thirty" as "7.30", and it was set for seven."""
    it = intents.match(unclear.mend("Set an alarm for 7.30 tomorrow morning."), NOW, {})
    assert it.name == "alarm" and it.args["time"] == "07:30"


def test_an_hour_before_something_is_not_one_in_the_morning():
    assert intents.match("Set an alarm for one hour before school.", NOW, {}) is None


# ---------- asking for just the bit that was missed ----------
@pytest.mark.parametrize("heard,ask", [
    ("Set an alarm for blah.", "what time you said"), ("Set an alarm for", "what time you said"), ("Set an alarm for half past.", "what time you said"),
    ("Set an alarm for grabble tomorrow morning.", "what time you said"), ("Set a timer for flurb minutes.", "how long you said")])
def test_the_missing_bit_is_asked_for_by_name(heard, ask):
    g = unclear.gap(heard, (), NOW)
    assert g and g.ask.startswith("Sorry, I didn't catch " + ask) and g.ask.endswith("?")


@pytest.mark.parametrize("heard", [
    "Set an alarm.", "Set an alarm for tomorrow.", "Set an alarm for school.", "Set a timer for the pasta.", "Wake me up at dawn.", "Set an alarm for noon.",
    "Set a timer for 15 minutes.", "Cancel my alarm for blah.", "What's a good alarm for kids?", "Set an alarm for when I need to leave.", "Play some music.",
    "Set a timer for an hour and a half.", "Did my alarm go off?"])
def test_it_does_not_say_sorry_when_nothing_was_missed(heard):
    assert unclear.gap(heard, (), NOW) is None


def test_a_time_the_ears_doubted_is_checked_not_set():
    assert unclear.gap("Set an alarm for 7:30 tomorrow.", ("7:30",), NOW).after == "tomorrow"
    assert unclear.gap("Remind me to ring the dentist at quarter to 9.", ("quarter",), NOW).before.endswith("dentist at")
    assert unclear.gap("Remind me to ring the dentist at quarter to 9.", ("dentist",), NOW) is None


# ---------- the whole thing, as he'd live it ----------
@pytest.fixture
def brain(settings, apis, claude):
    return make_brain(settings, apis, claude)


@pytest.mark.parametrize("answer", ["Half past seven.", "Um, half seven.", "I said 7.30."])
def test_the_answer_goes_where_the_hole_was(brain, answer):
    conv = Conversation()
    r = run(brain.handle("Set an alarm for grabble tomorrow morning.", conv))
    assert r.text == "Sorry, I didn't catch what time you said. What time?" and r.follow_up and not brain.alarms.list()
    run(brain.handle(answer, conv))
    assert [brain.alarms.now_local(brain.alarms.next_fire(a)).strftime("%H:%M") for a in brain.alarms.list()] == ["07:30"] and not brain.wanted.open


def test_a_timer_answered_with_just_a_number(brain):
    conv = Conversation()
    assert "how long you said" in run(brain.handle("Set a timer for flurb minutes.", conv)).text
    r = run(brain.handle("Fifteen.", conv))
    assert "15" in r.text or "fifteen" in r.text.lower()


def test_the_alarm_is_kept_if_he_says_something_else(brain):
    conv = Conversation()
    run(brain.handle("Set an alarm for blah.", conv))
    run(brain.handle("What time is it?", conv))
    assert [w.kind for w in brain.wanted.open] == ["alarm"] and not brain.alarms.list()
    assert "blah" not in brain.wanted.context()
    run(brain.handle("Half past seven.", conv))
    assert len(brain.alarms.list()) == 1


def test_never_mind_drops_it(brain):
    conv = Conversation()
    run(brain.handle("Set an alarm for blah.", conv))
    run(brain.handle("Never mind.", conv))
    assert not brain.wanted.open and not brain.alarms.list()


def test_room_talk_is_not_asked_about(brain):
    async def go():
        async def no():
            return False
        return await brain.handle("Set an alarm for blah.", Conversation(), {"for_me": asyncio.ensure_future(no())})
    assert run(go()).text == ""


def test_claude_is_told_which_words_were_doubted_only_when_there_are_some(brain):
    def sent(ctx):
        return str(run(brain._messages("Tell me about the Kennis club.", Conversation(), ctx)))
    assert '"kennis"' in sent({"unsure": ("kennis",)}) and "never make one up" in sent({"unsure": ("kennis",)})
    assert "weren't sure" not in sent({}) and "weren't sure" not in sent({"unsure": ("banana",)})


# ---------- the ears ----------
def test_which_words_were_doubted():
    assert stt.doubted([" Set", " an", " al", "arm", " for", " he", "aven", "."], [0, 0, 0, 0, 0, -0.1, -1.2, -3]) == ("heaven",)
    assert stt.doubted(None, None) == ()


@pytest.mark.parametrize("said,out", [
    ("Set an alarm for 7 tomorrow morning", "Set an alarm for 7 tomorrow morning."), ("What's the weather like tomorrow", "What's the weather like tomorrow?"),
    ("Remind me to", "Remind me to"), ("Set an alarm for half past", "Set an alarm for half past"), ("Who won the last", "Who won the last"),
    ("Pause it.", "Pause it."), ("", "")])
def test_the_full_stop_is_only_put_back_on_a_finished_line(said, out):
    assert stt.finish(said) == out


def test_both_ears_are_known_and_the_new_ones_are_downloaded():
    import setup_models
    d, files, url, _ = setup_models.EARS_MODELS["parakeet"]
    assert d == stt.PARAKEET_NEW and set(files) == set(stt.PARAKEET_FILES) and "unified" in url
