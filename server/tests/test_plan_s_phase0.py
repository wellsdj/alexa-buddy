"""Plan S, phase 0: the quick wins from the 20-21 Dec 2026 chats (made-up wording, close to what was said).

- "what software version are you?" went to Claude, which read an old memory note and said "zero point one".
- That old note ("Buddy answers its version number as zero point one", "missed updates mean Sci-Fi mode can't be turned
  on and no version number") stayed in memory for ever. Memory now drops anything that contradicts what Buddy knows.
- Buddy said "there's no sci-fi mode": its fact sheet never listed its modes.
- "play some music on Spotify" read out "Spotify error 403: Player command failed: Restriction violated" (Spotify
  refusing "play" because it was already playing: harmless, never to be said).
"""
import asyncio
import json
import time
from datetime import datetime

import httpx
import pytest

from buddy import intents, selfknow, version
from buddy.brain import Conversation
from buddy.memory import MemoryStore
from buddy.spotify import Spotify, SpotifyError
from test_spotify_speaker import FakeSpeaker, _no_sleep
from tests.test_claude import make_brain

run = asyncio.run


# ---------- the version question ----------
@pytest.mark.parametrize("said", [
    "what software version are you?", "What's your software version?", "what software version is this",
    "um what software version are you running", "which app version are you on", "what version is this",
    "what version number are you on?",
])
def test_every_way_of_asking_the_version_is_answered_by_a_rule(said):
    it = intents.match(said, datetime.now())
    assert it is not None and it.name == "update_number", said


@pytest.mark.parametrize("said", [
    "what software do you run on", "which version of python is that", "update my software", "what's the version of the song",
])
def test_things_that_are_not_the_version_question_are_left_alone(said):
    it = intents.match(said, datetime.now())
    assert it is None or it.name != "update_number", said


def test_the_version_is_said_without_asking_claude(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    r = run(brain.handle("what software version are you?", Conversation()))
    assert r.text == f"My version number is {version.spoken()}." and not claude.requests


# ---------- memory drops notes that contradict what Buddy knows ----------
STALE_VERSION = ("When asked its version number, Buddy answers in the style 'My version number is zero point one'. "
                 "Every update gets a new version number.")
STALE_ISSUES = ("Known Buddy issues: blue light comes on too much; missed updates mean Sci-Fi mode can't be turned on "
                "and no version number; sometimes waits for a reply when none is needed; start sound sometimes "
                "plays twice.")


@pytest.mark.parametrize("text", [
    STALE_VERSION, "Buddy's version number is 0.1.", "Buddy is on version 1.3 right now.",
    "Sci-fi mode doesn't exist yet.", "There's no sci-fi mode on Buddy.", "Buddy can't turn on sci-fi mode.",
])
def test_notes_that_contradict_buddys_own_facts_are_spotted(text):
    assert selfknow.clean_note(text) == "", text


@pytest.mark.parametrize("text", [
    "Wells loves anything sci-fi. Sci-fi mode is switched with 'sci-fi mode on' or 'sci-fi mode off'.",
    f"Buddy's version number is {version.UPDATE_NUMBER}.",
    "Wells wants the version number said slowly.",
    "Wells is learning about version control at school.",
    "Wells' sister is called Emma.",
])
def test_true_notes_are_kept_exactly(text):
    assert selfknow.clean_note(text) == text


def test_only_the_wrong_part_of_a_longer_note_goes():
    cleaned = selfknow.clean_note(STALE_ISSUES)
    assert "Sci-Fi" not in cleaned and "no version number" not in cleaned
    assert "blue light comes on too much" in cleaned and "start sound sometimes plays twice" in cleaned


def memory_file(tmp_path, *texts, pinned=()):
    items = [{"id": i + 1, "text": t, "category": "other", "pinned": (i + 1) in pinned, "source": "learned",
              "created": 1.0, "updated": 1.0} for i, t in enumerate(texts)]
    p = tmp_path / "memory.json"
    p.write_text(json.dumps({"next_id": len(items) + 1, "last_compaction": 0.0, "items": items}))
    return p


def test_old_wrong_notes_are_dropped_when_memory_loads_and_a_backup_is_kept(tmp_path):
    p = memory_file(tmp_path, STALE_VERSION, STALE_ISSUES, "Wells' sister is called Emma.")
    store = MemoryStore(p)
    texts = [m.text for m in store.list()]
    assert not any("zero point one" in t or "Every update gets" in t for t in texts)
    assert any("blue light comes on too much" in t and "Sci-Fi" not in t for t in texts)
    assert "Wells' sister is called Emma." in texts
    assert list((tmp_path / "memory_backups").glob("memory-*-facts.json"))  # the old file is kept
    assert [m.text for m in MemoryStore(p).list()] == texts  # and it stays fixed on the next load


def test_a_note_they_asked_for_themselves_is_never_dropped(tmp_path):
    p = memory_file(tmp_path, "Buddy's version number is 0.1 in the old notebook I keep.", pinned=(1,))
    assert len(MemoryStore(p).list()) == 1


def test_memory_refuses_to_learn_a_wrong_fact_about_buddy(tmp_path):
    store = MemoryStore(tmp_path / "memory.json")
    m, created = store.add("Buddy says its version number is zero point one.")
    assert not created and len(store) == 0
    m, created = store.add("Wells' sister is called Emma.")
    assert created and len(store) == 1


# ---------- Buddy knows its modes ----------
def test_the_fact_sheet_lists_sci_fi_mode_and_whether_its_on(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    sheet = selfknow.fact_sheet(brain, Conversation(), "modes")
    assert sheet.startswith("YOUR MODES") and "sci-fi mode" in sheet.lower() and "off" in sheet.lower()
    settings.update({"sci_fi": True})
    assert "right now: on" in selfknow.fact_sheet(brain, Conversation(), "modes")
    assert "YOUR MODES" in selfknow.fact_sheet(brain, Conversation())


# ---------- Spotify's harmless "Restriction violated" ----------
def spotify_with(settings, monkeypatch, handler):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    settings.update({"spotify_client_id": "abc123"})
    s = Spotify(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    s.state = {"refresh_token": "r", "access_token": "t", "expires_at": time.time() + 3600}
    s.speaker = FakeSpeaker()
    return s


def player_api(play_status, body):
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path))
        p = req.url.path
        if p == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": [{"id": "mac", "name": "Kitchen Mac", "is_active": True}]})
        if p == "/v1/me/player" and req.method == "GET":
            return httpx.Response(200, json={"is_playing": True})
        if p == "/v1/me/player/play":
            return httpx.Response(play_status, json=body)
        return httpx.Response(204)
    return handler, calls


RESTRICTED = {"error": {"status": 403, "message": "Player command failed: Restriction violated", "reason": "UNKNOWN"}}


def test_play_while_already_playing_is_not_an_error_to_read_out(settings, monkeypatch):
    handler, calls = player_api(403, RESTRICTED)
    s = spotify_with(settings, monkeypatch, handler)
    said = run(s.play(""))  # "play some music" / "carry on" while it's already playing
    assert "Restriction" not in said and "403" not in said and "error" not in said.lower()
    assert said == "" or "Carrying on" in said


def test_a_restriction_when_nothing_is_playing_says_so_gently_not_in_spotifys_words(settings, monkeypatch):
    calls = []

    def handler(req: httpx.Request):
        calls.append(req.url.path)
        p = req.url.path
        if p == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": [{"id": "mac", "name": "Kitchen Mac", "is_active": True}]})
        if p == "/v1/me/player" and req.method == "GET":
            return httpx.Response(200, json={"is_playing": False})
        if p == "/v1/me/player/play":
            return httpx.Response(403, json=RESTRICTED)
        return httpx.Response(204)
    s = spotify_with(settings, monkeypatch, handler)
    said = run(s.play(""))
    assert "Restriction" not in said and "403" not in said
    assert "hasn't started" in said  # the same honest line as any other play that didn't start


@pytest.mark.parametrize("status, message", [(500, "Server error"), (429, "API rate limit exceeded"),
                                              (403, "Player command failed: Cannot control device volume")])
def test_other_spotify_errors_never_read_out_a_status_code(settings, monkeypatch, status, message):
    handler, _ = player_api(status, {"error": {"status": status, "message": message}})
    s = spotify_with(settings, monkeypatch, handler)
    with pytest.raises(SpotifyError) as e:
        run(s._with_device("PUT", "/me/player/play"))
    assert str(status) not in str(e.value) and message not in str(e.value)
    assert s.last_error.startswith(str(status))  # the detail is kept for the logs and the settings page
