"""Plan S, phase 3: Buddy learns you.

From the 13-20 Dec 2026 chats: "Epic" heard as "Ethic", DJ mode heard as "Django", "Hello" as "Helen". 33 times he had to
correct Buddy (1 line in 14). Now:
 3a  a dictionary of his own words (artists, playlists, contacts, school subjects, family names, Buddy's own words) is
     built each night, and uncertain words are matched against it after the speech-to-text;
 3b  when he corrects Buddy, the pair (heard -> meant) is kept in data/misheard.json and fixed on every later line, with
     a page to delete wrong pairs;
 3c  "No, I wanted..." takes the last turn back and does the corrected request;
 3d  for a few seconds after music starts, "louder", "more like this", "who's this by", "no, the other one" need no
     "hey buddy".
All names here are made up.
"""
import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from buddy import intents, misheard, vocab
from buddy.brain import Conversation
from buddy.misheard import MisheardStore, parse_correction, redo_text
from buddy.vocab import Vocabulary

run = asyncio.run

TASTE = {"artists": ["Lynnic", "Aaron Decay", "Nu Aspect", "The Lanterns"],
         "top": [{"name": "Paper Boats", "artist": "The Lanterns"}],
         "liked": [{"name": "Somewhere", "artist": "Lynnic, ItsArius"}],
         "playlists": ["Epic", "Jazz", "Piano", "Somewhere", "Intense Trailer"]}


def vocabulary(**kw):
    v = Vocabulary()
    v.add_taste(TASTE)
    v.add_many(["Emma", "Tomasz", "Kitchen Mac", "Hilltown"], "contact")
    v.add_many(["Textiles", "Computer Studies", "Graphics"], "subject")
    v.add_many(["DJ mode", "sci-fi mode", "Spotify", "quiet mode"], "buddy")
    return v


# ---------- 3a: the dictionary ----------
def test_the_dictionary_holds_his_words_by_kind():
    v = vocabulary()
    kinds = {w.text: w.kind for w in v.words}
    assert kinds["Epic"] == "playlist" and kinds["Aaron Decay"] == "artist" and kinds["Paper Boats"] == "track"
    assert kinds["Emma"] == "contact" and kinds["Textiles"] == "subject" and kinds["DJ mode"] == "buddy"
    assert "ItsArius" in kinds  # a liked song's second artist counts too


def test_it_survives_being_saved_and_loaded(tmp_path):
    v = vocabulary()
    v.save(tmp_path / "vocab.json")
    assert {w.text for w in Vocabulary.load(tmp_path / "vocab.json").words} == {w.text for w in v.words}


@pytest.mark.parametrize("heard, fixed", [
    ("play some ethic", "play some Epic"),
    ("call tomas", "call Tomasz"),
    ("put on the lantern", "put on the Lanterns"),
    ("play nu aspects", "play Nu Aspect"),
    ("do I have textile tomorrow", "do I have Textiles tomorrow"),
    ("play aaron decaye", "play Aaron Decay"),
    ("play paper boats by linick", "play paper boats by Lynnic"),
    ("hey buddy sci fight mode on", "hey buddy sci-fi mode on"),
])
def test_a_word_that_nearly_sounds_like_one_of_his_is_fixed_when_asking_for_it(heard, fixed):
    out, changes = vocabulary().correct(heard)
    assert out == fixed and changes


@pytest.mark.parametrize("said", [
    "play something", "play some music", "what's the weather like", "play the piano", "play jazz", "I think that's ethical",
    "call me later", "turn the volume up", "what time is it", "tell me a joke", "play some jazzy music", "a good epic story",
    "set a timer for ten minutes",
    # things the first version got wrong on the real chats (made-up wording): long talk, "tell", "have" and "got" in talk
    "um I've got a long cable and I can't really see if there's a white wire in the box", "tell me a quick story",
    "it's a mode you can turn on", "what playlists do I have", "I have a mouth and no pen and paper", "my cousin is a good cook",
    "can you open the door", "I got the stuff for the weekend", "the fast one please",
])
def test_everyday_words_and_exact_matches_are_left_alone(said):
    out, changes = vocabulary().correct(said)
    assert out == said and not changes


def test_a_close_call_between_two_of_his_words_is_not_guessed():
    v = Vocabulary()
    v.add_many(["Emma", "Emmy"], "contact")
    assert v.correct("call emmo")[0] == "call emmo"  # two equally good matches: don't pick one


def test_the_original_case_and_punctuation_around_the_word_are_kept():
    assert vocabulary().correct("Play some ethic, please.")[0] == "Play some Epic, please."


def test_a_quiet_ear_isnt_overruled_outside_a_request():
    out, _ = vocabulary().correct("the ethic of it all")
    assert out == "the ethic of it all"  # not asking for anything, so no guessing


def test_the_nightly_build_collects_everything_from_the_data(tmp_path, settings):
    (settings.data_dir / "spotify_taste.json").write_text(json.dumps(TASTE))
    (settings.data_dir / "timetable.json").write_text(json.dumps(
        {"weeks": {"A": {"Monday": [{"subject": "Textiles"}, {"subject": "Science"}]}}}))
    hub = SimpleNamespace(settings=settings, contacts=SimpleNamespace(list=lambda: [SimpleNamespace(name="Emma")]),
                          memory=SimpleNamespace(list=lambda: [SimpleNamespace(text="Wells' cousin is Tomasz. He lives in Hilltown.")]),
                          music=SimpleNamespace(library=SimpleNamespace(playlists=lambda: {"Afterglow": 5})))
    v = vocab.build(hub)
    texts = {w.text for w in v.words}
    assert {"Epic", "Lynnic", "Emma", "Textiles", "Tomasz", "Hilltown", "Afterglow", "DJ mode", "sci-fi mode"} <= texts
    assert (settings.data_dir / "vocab.json").exists()


# ---------- 3b: what he corrected ----------
@pytest.mark.parametrize("said, meant", [
    ("No, I said Epic", "Epic"), ("no I meant the lantern", "the lantern"), ("No, I wanted DJ mode", "DJ mode"),
    ("I said Epic, not ethic", "Epic"), ("Not that, DJ mode", "DJ mode"), ("no it's Epic", "Epic"),
    ("Hey buddy, no I said call Emma", "call Emma"),
])
def test_a_correction_is_spotted_with_what_he_meant(said, meant):
    assert parse_correction(said) == meant


@pytest.mark.parametrize("said", [
    "No", "no thanks", "I said hello to him yesterday", "no I don't think so", "I wanted to go swimming", "no I'm good",
    "play something else", "that's not what I like",
])
def test_ordinary_lines_are_not_corrections(said):
    assert parse_correction(said) is None


def test_the_mishearing_is_found_by_comparing_with_the_line_before():
    new, pair = redo_text("play some ethic", "Epic")
    assert new == "play some Epic" and pair == ("ethic", "Epic")
    new, pair = redo_text("play django on spotify", "DJ mode")
    assert new == "play DJ mode on spotify" and pair == ("django", "DJ mode")
    new, pair = redo_text("call helen", "call Emma")  # the whole request was repeated
    assert new == "call Emma" and pair == ("helen", "Emma")


def test_a_correction_that_has_nothing_to_do_with_the_line_before_does_nothing():
    assert redo_text("what time is it", "Epic") == (None, None)


def store(tmp_path):
    return MisheardStore(tmp_path / "misheard.json")


def test_pairs_are_kept_counted_and_applied_to_later_lines(tmp_path):
    s = store(tmp_path)
    s.learn("ethic", "Epic")
    s.learn("Ethic", "Epic")  # again
    assert len(s.pairs) == 1 and s.pairs[0].count == 2
    assert s.apply("play some ethic please") == ("play some Epic please", ["ethic"])
    assert s.apply("what is an ethical dilemma")[0] == "what is an ethical dilemma"  # whole words only
    assert MisheardStore(tmp_path / "misheard.json").pairs[0].meant == "Epic"  # kept on disk


def test_a_pair_can_be_deleted_and_stays_deleted(tmp_path):
    s = store(tmp_path)
    s.learn("ethic", "Epic")
    pid = s.pairs[0].id
    assert s.delete(pid) and not s.delete(pid)
    assert s.apply("play ethic")[0] == "play ethic" and not MisheardStore(tmp_path / "misheard.json").pairs


def test_a_pair_to_itself_or_to_nothing_is_never_kept(tmp_path):
    s = store(tmp_path)
    s.learn("epic", "Epic")
    s.learn("", "Epic")
    s.learn("ethic", "")
    assert not s.pairs


def test_the_list_has_a_page_with_delete_buttons(settings):
    from fastapi.testclient import TestClient
    from buddy.main import create_app
    app = create_app(settings)
    with TestClient(app) as c:
        hub = app.state.hub
        hub.misheard.learn("ethic", "Epic")
        items = c.get("/api/misheard").json()["pairs"]
        assert items[0]["heard"] == "ethic" and items[0]["meant"] == "Epic"
        page = c.get("/misheard").text
        assert "/api/misheard" in page and "Delete" in page
        assert c.delete(f"/api/misheard/{items[0]['id']}").json()["ok"]
        assert c.get("/api/misheard").json()["pairs"] == []
        assert c.delete("/api/misheard/nope").status_code == 404


# ---------- 3c: the whole turn ----------
def session(settings, said_first, reply_first, correction, taste=True):
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    hub.vocab = vocabulary()
    heard = []

    async def handle(text, conv, ctx=None):
        heard.append(text)
        from buddy.brain import Reply
        return Reply("Playing it on Spotify.", intent="music")
    hub.brain.handle = handle
    hub.conv.add("user", said_first)
    hub.conv.add("assistant", reply_first)
    hub.conv.last_reply = reply_first
    return hub, s, spoken, heard


def test_django_for_dj_mode_the_correction_plays_dj_mode(settings):
    hub, s, spoken, heard = session(settings, "play django on spotify", "I couldn't find Django on Spotify.", "")
    run(hub.respond(s, "No, I wanted DJ mode"))
    assert heard == ["play DJ mode on spotify"]
    assert [p.heard for p in hub.misheard.pairs] == ["django"] and hub.misheard.pairs[0].meant == "DJ mode"
    # the wrong turn is gone from the conversation, so Claude isn't confused by it
    assert not any("django" in m["content"].lower() or "couldn't find" in m["content"].lower() for m in hub.conv.history[:2])


def test_the_next_time_it_is_fixed_before_anyone_corrects_it(settings):
    hub, s, spoken, heard = session(settings, "play django on spotify", "I couldn't find Django on Spotify.", "")
    run(hub.respond(s, "No, I wanted DJ mode"))
    heard.clear()
    run(hub.respond(s, "play django"))
    assert heard == ["play DJ mode"]


def test_ethic_for_epic(settings):
    hub, s, spoken, heard = session(settings, "play some ethic", "Playing Ethics by Someone on Spotify.", "")
    run(hub.respond(s, "No, I said Epic"))
    assert heard == ["play some Epic"] and hub.misheard.pairs[0].heard == "ethic"


def test_a_correction_with_no_line_to_correct_goes_to_the_brain_as_it_is(settings):
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    seen = []

    async def handle(text, conv, ctx=None):
        from buddy.brain import Reply
        seen.append(text)
        return Reply("Okay.", intent="llm")
    hub.brain.handle = handle
    run(hub.respond(s, "No, I wanted DJ mode"))
    assert seen == ["No, I wanted DJ mode"] and not hub.misheard.pairs


def test_the_chat_shows_what_it_took_the_line_to_mean(settings):
    hub, s, spoken, heard = session(settings, "play some ethic", "Playing Ethics.", "")
    events = []
    real = hub.broadcast_ui

    async def spy(msg, exclude=None):
        events.append(msg)
        await real(msg, exclude)
    hub.broadcast_ui = spy
    run(hub.respond(s, "No, I said Epic"))
    assert any(e.get("role") == "note" and "Epic" in e.get("text", "") for e in events)


def test_the_dictionary_fixes_a_line_on_its_way_in(settings):
    hub, s, spoken, heard = session(settings, "hello", "Hi.", "")
    run(hub.respond(s, "call tomas"))
    assert heard == ["call Tomasz"] and hub.log and any(e["event"] == "vocab_fixed" for e in hub.log)


# ---------- 3d: follow-ups for a few seconds after music starts ----------
@pytest.mark.parametrize("said", ["louder", "more like this", "who's this by", "no, the other one", "like this",
                                  "turn it up", "quieter", "skip this one", "what is this"])
def test_these_are_music_follow_ups(said):
    assert intents.music_follow_up(said), said


@pytest.mark.parametrize("said", ["what time is it", "set a timer", "I like pizza", "call mum", "louder than a bomb on the news"])
def test_other_things_are_not(said):
    assert not intents.music_follow_up(said), said


def music_hub(settings, started_ago):
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    state = SimpleNamespace(started_at=time.time() - started_ago, level_db=-30.0)
    hub.music = SimpleNamespace(active=True, state=state)
    return hub


def test_the_window_is_eight_seconds_from_when_the_music_started(settings):
    assert music_hub(settings, 3).music_follow_window()
    assert not music_hub(settings, 12).music_follow_window()
    hub = music_hub(settings, 3)
    hub.music.active = False
    assert not hub.music_follow_window()


def test_a_follow_up_in_the_window_is_accepted_without_a_known_voice_or_hey_buddy(settings):
    import numpy as np
    from buddy.stt import Heard
    hub = music_hub(settings, 2)
    from tests.test_quiet_wake import setup
    hub2, s, ws, spoken = setup(settings, "")
    hub2.music = hub.music
    accepted = []

    async def accept(sess, text, stt_ms=0):
        accepted.append(text)
    hub2._accept = accept

    async def transcribe(pcm, prompt="", speech_seconds=1.0):
        return Heard("louder", 0.95)
    hub2.stt.transcribe = transcribe
    run(hub2.process_audio(s, np.zeros(16000, np.int16), 1.0, silent="remote"))
    assert accepted == ["louder"]


def test_after_the_window_a_stranger_saying_louder_is_still_ignored(settings):
    import numpy as np
    from buddy.stt import Heard
    hub2 = music_hub(settings, 30)
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    hub.music = hub2.music
    accepted = []

    async def accept(sess, text, stt_ms=0):
        accepted.append(text)
    hub._accept = accept

    async def transcribe(pcm, prompt="", speech_seconds=1.0):
        return Heard("louder", 0.95)
    hub.stt.transcribe = transcribe
    run(hub.process_audio(s, np.zeros(16000, np.int16), 1.0, silent="remote"))
    assert accepted == []  # (nobody Buddy knows said it, and it's not within a few seconds of the music starting)


# ---------- the commands behind the follow-ups ----------
def intent(said):
    it = intents.match(said, datetime.now())
    return (it.name, it.args.get("action")) if it else None


@pytest.mark.parametrize("said, expected", [
    ("more like this", ("music", "similar")), ("play something like this", ("music", "similar")),
    ("who's this by", ("music", "now_playing")), ("who is this", ("music", "now_playing")),
    ("louder", ("volume", None)), ("skip this one", ("music", "next")),
])
def test_the_commands_the_follow_ups_become_are_understood(said, expected):
    assert intent(said) == expected


@pytest.mark.parametrize("said, command", [("no, the other one", "next song"), ("Okay, louder please", "louder"),
                                           ("like this", "favourite this song"), ("hey buddy louder", "louder"),
                                           ("not this one", "next song")])
def test_a_follow_up_becomes_a_plain_command(said, command):
    assert intents.music_follow_up(said) == command
    assert intent(command) is not None  # and the brain understands that command


def test_more_like_this_asks_a_small_model_for_a_similar_artist_and_plays_it(settings, apis, claude, monkeypatch):
    from tests.test_claude import make_brain
    brain = make_brain(settings, apis, claude)
    brain.music = SimpleNamespace(state=SimpleNamespace(title="Paper Boats", artist="The Lanterns, ItsArius"))
    asked = []

    async def small_text(groq, llm, system, prompt, **kw):
        asked.append(prompt)
        return "The Lanterns, Moonrise Club, Tidewater", "groq"
    monkeypatch.setattr("buddy.groq.small_text", small_text)
    played = []

    async def play(act, query, kind, shuffle=False):
        played.append((act, query, kind))
        return f"Playing {query} on Spotify."
    brain._spotify = play
    said = run(brain._similar())
    assert played == [("play", "Moonrise Club", "artist")]  # not the same artist again
    assert "Moonrise Club" in said
    assert asked and "Paper Boats" in asked[0] and "Wells" not in asked[0] and (not settings["user_name"] or settings["user_name"] not in asked[0])


def test_more_like_this_with_nothing_playing_says_so(settings, apis, claude):
    from tests.test_claude import make_brain
    brain = make_brain(settings, apis, claude)
    brain.music = SimpleNamespace(state=SimpleNamespace(title="", artist=""))
    assert "not sure what's playing" in run(brain._similar())
