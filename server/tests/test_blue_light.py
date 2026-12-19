"""The blue light shouldn't come back on after the conversation has clearly ended (check-up, 15 Dec)."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from buddy import intents
from buddy.brain import signs_off

NOW = datetime(2026, 12, 8, 16, 30, tzinfo=ZoneInfo("Europe/London"))


@pytest.mark.parametrize("text", ["all good", "nothing else", "no that's everything", "good night", "night night",
                                  "talk later", "talk to you later", "ta ra", "that's all", "ok bye buddy"])
def test_your_sign_offs_send_it_quiet(text):
    i = intents.match(text, NOW)
    assert i is not None and i.name == "off"


@pytest.mark.parametrize("text", ["turn off the light in ten minutes", "what's good for dinner", "all the good ones",
                                  "set an alarm", "good morning"])
def test_ordinary_sentences_are_not_taken_as_goodbye(text):
    i = intents.match(text, NOW)
    assert i is None or i.name != "off"


@pytest.mark.parametrize("text", ["Anytime.", "No worries!", "You're welcome. Talk later!", "Sleep well.",
                                  "Done, alarm's set for seven. Have a lovely evening.", "Take care.", "See you tomorrow."])
def test_buddy_closing_the_conversation_does_not_keep_listening(text):
    assert signs_off(text)


@pytest.mark.parametrize("text", ["Do you want me to set an alarm for that?", "Anytime you like, what time?",
                                  "It's ten degrees and dry.", "Sunny later this afternoon.", "I'll see you at the game, won't I?", ""])
def test_a_question_or_an_answer_keeps_the_conversation_open(text):
    assert not signs_off(text)
