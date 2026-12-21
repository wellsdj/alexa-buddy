"""Plan S phase 4c: voice style. One or two sentences, no filler question, not every answer opening with their name,
humour in chat and not in commands."""
from buddy import closers, personality
from buddy.brain import SYSTEM, SYSTEM_STATIC


def test_a_habitual_name_on_the_front_is_dropped():
    assert closers.drop_name_opener("Wells, the capital is Canberra.", "Wells") == "The capital is Canberra."
    assert closers.drop_name_opener("Right, Wells, it's 12 degrees out.", "Wells") == "It's 12 degrees out."
    assert closers.drop_name_opener("Alright Wells - that's done.", "Wells") == "That's done."
    assert closers.drop_name_opener("okay wells, it's seven.", "Wells") == "It's seven."


def test_the_name_stays_when_it_means_something():
    for kept in ["Wells!", "Wells is the one who asked.", "That's a tough one, Wells. I'm sorry.", "It's done.",
                 "Hey Wells, welcome back.".replace("Hey Wells,", "Welcome back, Wells.")]:
        assert closers.drop_name_opener(kept, "Wells") == kept
    assert closers.drop_name_opener("Wells, hi.", "") == "Wells, hi."  # no name known: nothing to drop


def test_a_streamed_answer_loses_the_name_opener_but_a_set_greeting_keeps_it(settings):
    from tests.test_quiet_wake import setup
    from buddy.speech import SpeechStream
    settings.update({"user_name": "Wells"})
    hub, s, ws, spoken = setup(settings, "")
    sp = SpeechStream(hub, None, live=None, allowed=None)
    sp.add_text("Hey Wells!")  # a set line: kept
    sp.feed("Wells, the capital is Canberra. It's lovely there.")
    sp.all_written()
    assert sp.text == "Hey Wells! The capital is Canberra. It's lovely there."


def test_the_voice_text_says_where_the_jokes_go_and_both_prompts_agree():
    assert personality.VOICE.strip() in SYSTEM_STATIC
    assert "Commands" in personality.VOICE and "get none" in personality.VOICE
    assert "Nearly every" not in personality.VOICE and "confirmation gets one quip" not in personality.VOICE
    assert "their name as a habit" in personality.VOICE
    for fixed in ("What can I do for you?",):
        assert fixed in SYSTEM  # (the rule against it, in words)
