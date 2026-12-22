"""Buddy looking at, and changing, its own settings (the get_settings / change_setting tools).

Only the settings below can be seen or changed this way, each with a safe range. API keys, the
access token and location aren't here, so Buddy can never read them out or break them.
"""
from __future__ import annotations

from typing import Any

# name: (kind, range or choices, what it means in plain words)
SETTABLE: dict[str, tuple[str, Any, str]] = {
    "volume": ("int", (0, 10), "speaker volume, music included"),
    "voice_speed": ("float", (0.7, 1.2), "how fast you talk (1.0 is normal)"),
    "end_of_speech_ms": ("int", (300, 2000), "how long a pause means they've finished talking, in ms (longer: "
                                             "fewer cut-offs but slower answers)"),
    "listen_sensitivity": ("float", (0.15, 0.5), "after 'hey buddy', how easily a quiet voice counts as talking "
                                                 "(lower picks up quieter voices, but more noise too)"),
    "device_mic_shift": ("int", (10, 18), "desk unit mic loudness (lower is louder; each step doubles it)"),
    "wake_threshold": ("float", (0.2, 0.9), "how sure you must be you heard 'hey buddy' (lower wakes more easily, "
                                            "but more by mistake)"),
    "wake_sure_threshold": ("float", (0.5, 0.98), "how sure you must be of 'hey buddy' to play the wake noise straight "
                                                   "away (below it: listen quietly and only answer if it was for you)"),
    "max_listen_s": ("int", (5, 180), "safety stop: the longest Buddy listens to one go, in seconds"),
    "patience_start_s": ("int", (0, 60), "after this many seconds of talking, Buddy waits longer before answering (0 = never)"),
    "patience_ramp_s": ("int", (5, 120), "how many seconds it takes the wait to grow to its longest"),
    "patience_cap_ms": ("int", (600, 4000), "the longest pause Buddy waits for after a long sentence, in ms"),
    "wake_sound": ("int", (1, 2), "the turn-on sound after 'hey buddy': 1 is their own recording, 2 the original"),
    "reminder_volume": ("int", (0, 10), "how loud the reminder sound is, at least (0-10)"),
    "night_volume": ("int", (-1, 10), "Buddy's volume at night (0-10; -1 means it doesn't change at night)"),
    "night_from": ("int", (0, 23), "the hour night starts (24-hour clock)"),
    "night_until": ("int", (0, 23), "the hour night ends (24-hour clock)"),
    "sound_set": ("choice", ("off", "glass", "ship", "calm"), "Buddy's little sounds (a tick when it heard you, a hum "
                                                             "while it thinks, rising for done, falling for a problem): "
                                                             "off, or one of three styles (listen on the /sounds page)"),
    "spotify_mix_artists": ("text", 120, "the artists their Spotify mixes lead with (comma separated)"),
    "music_source": ("choice", ("spotify", "folder"), "where 'play X' plays from: Spotify, or their music folder "
                                                   "on the Mac (the other one only when they name it)"),
    "music_remote": ("bool", None, "while music plays, their own voice can say stop, pause, next or turn it down "
                                   "without 'hey buddy'"),
    "follow_up": ("choice", ("off", "questions", "always"), "keep listening after you speak: never, only after a "
                                                           "question, or always"),
    "online_on": ("bool", None, "doing jobs on websites for the user, like booking"),
    "echo_cancel": ("bool", None, "the board takes Buddy's own voice out of what the mic hears"),
    "sound_effects": ("bool", None, "switch-on, 'hey buddy' and 'didn't hear anything' sounds"),
    "greet_by_voice": ("bool", None, "say hello by name, and ask new voices who they are"),
    "sci_fi": ("bool", None, "sci-fi mode: they can talk over you, long jobs run in the background, you speak "
                             "up when something matters, plan days and do a few things on the Mac"),
    "barge_in": ("bool", None, "people you know can talk over you to stop you"),
    "fact_check": ("bool", None, "double-check factual answers"),
    "reword_builtin": ("bool", None, "vary the wording of simple confirmations (alarm set, thanks) with the free Groq model"),
    "reword_replies": ("bool", None, "say quick replies (timers, weather) in your own words"),
    "speak_mode": ("choice", ("whole", "stream"), "whole: write all of an answer, then say it in one smooth go; "
                   "stream: start talking with the first sentence while the rest is written (quicker)"),
    "stream_replies": ("bool", None, "start talking while your answer is still being written (faster)"),
    "early_transcribe": ("bool", None, "start writing down their words at the first pause (faster)"),
    "warm_connections": ("bool", None, "connect to Claude and the voice as soon as 'hey buddy' is heard (faster)"),
    "one_brain": ("bool", None, "let Claude work out everything but short, plain commands (off: the old quick rules)"),
    "fast_haiku": ("bool", None, "quick everyday answers (no thinking first, short instructions)"),
    # Which Claude answers (only Haiku 5.5 and Sonnet 5.5: Wells's rule). choose_model is the easy way to change these.
    "claude_fast_model": ("choice", ("claude-haiku-5-5", "claude-sonnet-5-5"), "the model for everyday answers"),
    "claude_smart_model": ("choice", ("claude-haiku-5-5", "claude-sonnet-5-5"), "the model for harder questions "
                                                                              "(after \"one sec\")"),
    "claude_judge_model": ("choice", ("claude-haiku-5-5", "claude-sonnet-5-5"), "the model that checks whether "
                                                                              "something was said to you, and "
                                                                              "fact-checks answers"),
    "groq_enabled": ("bool", None, "use Groq (free) for small, non-personal text jobs"),
    "groq_daily_calls": ("int", (0, 2000), "most Groq calls a day before Buddy stops using it"),
    "conversation_mode": ("bool", None, "stay nearby for 3 minutes after an answer, so a voice you know needs no hey buddy"),
    "earshot_on": ("bool", None, "keep the last 5 minutes of speech in memory (never saved) for \"did you hear that?\""),
    "smart_questions": ("bool", None, "let the smarter model answer questions that need working out (a bit slower, a bit dearer)"),
    "head_start": ("bool", None, "begin thinking while making sure they've finished talking (faster, a little dearer)"),
    "play_hold_ms": ("int", (100, 1000), "sound collected before you start talking, in ms (raise if you stutter)"),
    "strip_brightness": ("int", (0, 255), "light strip brightness"),
    "strip_leds": ("int", (1, 60), "how many lights are on the strip"),
    "heartbeat_light": ("bool", None, "a dim blink on the lights while idle, to show the desk unit is working"),
    "room_listening_on": ("bool", None, "also answer room talk that's clearly meant for you, without 'hey buddy'"),
    "morning_briefing": ("bool", None, "weather and the day's reminders after a morning alarm"),
    "snooze_minutes": ("int", (1, 30), "snooze length in minutes"),
    "default_alarm_sound": ("int", (0, 20), "alarm sound number used when none is chosen (0 = beeps)"),
    "temperature_unit": ("choice", ("celsius", "fahrenheit"), "temperature unit"),
    "tts_engine": ("choice", ("auto", "elevenlabs", "piper"), "your voice service (auto: ElevenLabs, offline "
                                                             "voice if that fails)"),
    "user_name": ("text", 40, "the main user's name"),
    "voice_id_on": ("bool", None, "notice who is talking by their voice"),
    "voice_learn_on": ("bool", None, "keep learning voices from everyday talk"),
    "voice_id_threshold": ("float", (0.2, 0.7), "how alike a voice must be to count as someone you know"),
    "voice_trust_seconds": ("int", (20, 300), "seconds of a new voice you need before naming them"),
    "timing_log": ("bool", None, "time every answer (the Speed tab)"),
}

_TRUE = {"true", "yes", "on", "1", "enable", "enabled"}
_FALSE = {"false", "no", "off", "0", "disable", "disabled"}


def describe(settings) -> str:
    lines = []
    for name, (kind, rng, what) in SETTABLE.items():
        v = settings[name]
        allowed = (f"{rng[0]}-{rng[1]}" if kind in ("int", "float") else "/".join(rng) if kind == "choice"
                   else "on/off" if kind == "bool" else "text")
        shown = ("on" if v else "off") if kind == "bool" else v
        lines.append(f"- {name} = {shown} ({allowed}): {what}")
    return "\n".join(lines)


def change(settings, name: str, value) -> tuple[bool, str]:
    """Check and apply one change. Returns (changed, a note for the model)."""
    name = str(name or "").strip()
    if name not in SETTABLE:
        return False, f"'{name}' isn't a setting you can change. Ones you can: {', '.join(SETTABLE)}."
    kind, rng, what = SETTABLE[name]
    old = settings[name]
    try:
        if kind == "bool":
            t = str(value).strip().lower()
            if t not in _TRUE | _FALSE:
                raise ValueError
            new: Any = t in _TRUE
        elif kind in ("int", "float"):
            num = float(value)
            num = min(max(num, rng[0]), rng[1])  # kept inside the safe range
            new = int(round(num)) if kind == "int" else round(num, 2)
        elif kind == "choice":
            new = str(value).strip().lower()
            if new not in rng:
                raise ValueError
        else:
            new = " ".join(str(value).split())[:rng]
            if not new:
                raise ValueError
    except (TypeError, ValueError):
        return False, f"'{value}' doesn't work for {name} ({what})."
    if new == old:
        return False, f"{name} is already {old}."
    settings.update({name: new})
    clamped = kind in ("int", "float") and float(value) != float(new)
    return True, (f"Changed {name} ({what}) from {old} to {new}"
                  + (f" ({value} is outside the safe range)" if clamped else "") + ".")
