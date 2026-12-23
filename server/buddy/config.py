"""Settings: defaults, .env keys, and UI-editable overrides saved to data/settings.json."""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = ROOT / "models"
WEB_DIR = ROOT / "web"
DATA_DIR = Path(os.environ.get("BUDDY_DATA_DIR", ROOT / "data"))

load_dotenv(ROOT / ".env")

# Claude Haiku answers everything. (Groq was used once for room listening; it's gone now.)
DEFAULTS: dict[str, Any] = {
    "settings_version": 6,
    "assistant_name": "Buddy",
    "user_name": "",
    "twilio_account_sid": "",  # Buddy's own phone line (twilio_line.py); the Auth Token is kept with the keys
    "twilio_number": "",
    "email_address": "",  # your Gmail address: emails Buddy sends for you come from it
    "memory_sorted": False,  # Dec 2026: every memory given a category (and contact details moved to Contacts) once
    "location_name": "Richmond, London",
    "latitude": 51.4613,
    "longitude": -0.3037,
    "timezone": "Europe/London",
    "temperature_unit": "celsius",
    "room_listening_on": False,  # off: Buddy only wakes for "hey buddy" (True: also answers room talk meant for it)
    "claude_fast_model": "claude-haiku-5-5",
    "claude_smart_model": "claude-sonnet-5-5",  # hard questions ("one sec..."): Sonnet, smarter but slower
    "claude_judge_model": "claude-sonnet-5-5",  # "was that said to me?": Haiku got it wrong both ways (Dec 2026)
    "tts_engine": "auto",  # auto | elevenlabs | piper | browser
    "elevenlabs_voice_id": "JBFqnCBsd6RMkjVDRZzb",  # the voice in use; "George": warm British male
    "checkup_file": "",  # the check-up page (checkup.py); empty = "Buddy check-up.md" in your home folder
    "music_folder": "",  # the tracks Buddy plays (music.py); empty = "Buddy Music" in your home folder
    "music_volume": 100,  # music on its own, 0-100, on top of Buddy's volume
    "alarm_sounds_folder": "",  # empty = look for a "sounds for buddy alarm" folder (Desktop, Documents...)
    "alarm_sound_picked": False,  # they've chosen a sound once, so it isn't asked every time
    "default_alarm_sound": 1,  # used when you don't pick one (0 = the desk unit's beeps)
    "strip_leds": 15,  # LEDs on the strip behind the grille (count them after cutting)
    "strip_brightness": 70,  # 0-255
    "heartbeat_light": True,  # a dim blink every 3 s while Buddy is idle: green = fine, amber = near a limit
    "study_cloud_url": "https://studdy-buddy-uk.vercel.app",  # Study Buddy online
    "fact_check": True,  # check factual answers before saying them; retry with search / thinking if they fail
    "reword_builtin": True,  # Plan S 4d: simple confirmations (alarm set, thanks...) varied by Groq, facts checked, 0.8 s limit
    "reword_replies": True,  # quick replies (timers, weather...) said in Claude's own words, not word-for-word
    "voices": [],  # up to 8 of {"name": ..., "id": ...}; "change your voice" cycles through them
    "elevenlabs_model": "eleven_flash_v2_5",
    "credit_spread": True,  # the daily voice budget follows the ElevenLabs account: what's left this month over the days left
    "daily_credit_budget": 2000,  # ElevenLabs credits Buddy may spend a day (credits.py); past it the free offline voice speaks till midnight. 0 = no limit
    "voice_speed": 0.9,
    "piper_voice": "",  # path to a Piper .onnx voice; empty = first one found in data/voices
    "wake_threshold": 0.5,
    "wake_verify_threshold": 0.15,
    # Above this, Buddy is sure it heard "hey buddy": the wake noise and the light. Between wake_threshold and this,
    # it listens quietly and only answers if the words show it was for Buddy (no noise either way).
    "wake_sure_threshold": 0.8,
    "mac_video_check": True,  # a video playing on the Mac makes Buddy careful, like the TV (macmedia.py)
    "spotify_speaker": True,  # Spotify plays in the Mac's Spotify app, and its sound goes to the radio (Buddy Audio)
    "spotify_client_id": "",
    "spotify_mix_artists": "",  # "play some music" / "a mix" leads with these artists (comma separated; set on the Mac)
    "music_source": "spotify",  # "play X": from Spotify (once its controls are signed in) or the music folder  # your free Spotify app (developer.spotify.com), so Buddy can choose what plays
    "music_remote": True,  # while music plays, your own voice can say "stop", "next", "turn it down" without "hey buddy"
    "soft_follow_up": True,  # after an answer with no question: a few seconds of quiet listening (no light), same voice only
    "follow_up": "questions",  # off | questions | always: "questions" keeps listening after an answer only if it asked
    "auto_company": True,  # lots of talk without "hey buddy" (family chatting, a video): Buddy gets careful for a while
    "strict_evenings": True,  # after 18:00 the faintest "hey buddy" hits are ignored
    "end_of_speech_ms": 600,  # quiet this long = you've finished (was 800; lower is faster but may cut you off).
    # A plainly finished question or command doesn't wait this long (hub.FINISHED_AFTER_MS).
    "echo_removal": True,  # take the radio's own sound (Buddy's voice, the music) out of what the mic heard before it's transcribed
    "early_transcribe": True,  # start writing down your words at the first pause, before the end is decided
    # Just after "hey buddy", how speech-like a sound must be to count as you talking (0-1). Was 0.5,
    # which missed quiet voices: the light came on, then went off after 6 s.
    "listen_sensitivity": 0.3,
    "timing_log": True,
    "speak_mode": "stream",  # stream: start with the first sentence while the rest is still being written (quicker;
    # the default again since Dec 2026, waiting for the whole answer felt slow) | whole: write it all, then say it
    "stream_replies": True,  # speak Claude's answer while it's still being written (off: wait for all of it)
    "play_hold_ms": 350,  # sound collected before Buddy starts playing a streamed answer (raise if it stutters)
    "warm_connections": True,
    "fast_haiku": True,
    "groq_enabled": True,  # use Groq (free plan) for small, non-personal text jobs; needs a Groq key
    "moments_on": True,  # an evening rundown said once a day from 7pm (skipped when voice credits are low)
    "coding_daily_budget_gbp": 2.0,  # the coder (Plan B): it never spends more than this in a day on coding
    "coding_task_max_gbp": 1.5,  # a coding job that could cost more than this is only started from the /coder page
    "projects": {},  # folders Buddy may work in besides ~/BuddyTest: {"name": "/path"} (added by voice, with a yes)
    "inbox_on": True,  # watch Gmail (read only) for the senders in inbox_watch; needs the Gmail app password
    "inbox_watch": [  # who to tell you about: a label to say, and a pattern matched against the From line
        {"label": "Vinted", "pattern": "vinted"},
        {"label": "Claude", "pattern": "anthropic|claude"},
        {"label": "Matthew de Tere", "pattern": "matt?hew.{0,4}de.?t[eè]rr?[eè]?"}],
    "groq_model": "openai/gpt-oss-120b",  # change in Settings if Groq retires it
    "groq_daily_calls": 300,  # stop leaning on Groq after this many calls a day (the free plan has limits)
    "conversation_mode": True,  # after an answer, stay nearby for 3 minutes: his voice needs no "hey buddy"
    "earshot_on": True,  # "did you hear that?": the last 5 minutes of speech, in memory only (earshot.py)
    "smart_questions": True,  # "why", "how does", "plan this": Sonnet answers (about a second slower, and right more often)
    "head_start": True,  # begin on the answer during the end-of-speech wait; thrown away if they carry on talking
    # Stage 4: only short, plain commands are answered by rule; everything else is Claude's. Off: the old way.
    "one_brain": True,
    "online_on": True,  # Buddy can do jobs on websites (booking etc.), asking before anything final
    "online_show_browser": True,  # show the browser window on the Mac (so you can log in and watch)
    # After this many seconds of work on a web job Buddy says it's still going and asks "keep going, or take a
    # look?". It does NOT pause while it asks. 0 = never ask.
    "online_checkin_s": 120,
    "school_portal_url": "https://www.bromcomvle.com/",  # their school's Bromcom login page
    "school_name": "",  # helps Buddy find the right Bromcom login
    "tennis_courts": "4, 5, 6",  # Pensford courts to pick first, in order (the rest only if these are taken)
    "echo_cancel": True,  # the board takes Buddy's own voice out of the mic (firmware 1.7.0+)
    "sound_effects": True,  # switch-on, "hey buddy" heard, and "didn't hear anything" sounds
    "sound_set": "off",  # Plan S 4a: which sound language (glass, ship or calm; see /sounds). "off" until chosen
    "wake_sound": 1,  # the "hey buddy" turn-on sound: 1 = their own recording (data/sounds/wake1.pcm), 2 = the original
    # In the evening the "hey buddy" noise and the "didn't hear anything" noise are off (the light still shows
    # Buddy is listening). Hours on the 24-hour clock: from 18 (6pm) until 6 the next morning. Same number = never.
    "evening_quiet_from": 18,
    "evening_quiet_until": 6,
    "texting_on": False,  # off: Buddy neither sends nor announces texts, and isn't told it could
    "sci_fi": False,  # sci-fi mode: talk over it, background jobs, speaking up, day plans, the Mac
    "barge_in": False,  # just talking over Buddy stops it (off: its own voice could do it too; "hey buddy" always works)  # everyday answers: no thinking first, short cached instructions, 1-2 sentences  # connect to Claude and the voice as soon as "hey buddy" is heard  # sound collected before Buddy starts playing a streamed answer  # one line per spoken turn with how long each stage took (data/timings.jsonl)
    "voice_id_on": True,  # notice who is speaking (needs a saved voice on the "Your voice" tab)
    "voice_id_threshold": 0.35,  # how alike a voice must be to count as that person (0-1)
    "voice_trust_seconds": 60,  # a new voice is only named once Buddy has heard this much of it
    "voice_learn_on": True,  # keep learning voices from everyday talk (makes recognition better over time)
    "greet_by_voice": True,  # "Hey <name>!" when someone it knows starts talking; "Who's this?" for a new voice
    "max_listen_s": 120,  # a safety stop only (was 15, which cut long sentences off); patience_* decides the pause
    "patience_start_s": 10,  # after this many seconds of talking the pause that ends your turn starts to grow...
    "patience_ramp_s": 30,  # ...over this many more seconds...
    "patience_cap_ms": 2000,  # ...up to this, and stays there. patience_start_s 0 = off
    "snooze_minutes": 9,
    "morning_briefing": True,
    "reminder_volume": 7,  # how loud the reminder sound is at least (0-10), however low Buddy's voice is turned
    "night_volume": 3,  # Plan S 7b: Buddy's own volume (0-10) from night_from until night_until; -1 = no night volume
    "night_from": 22,
    "night_until": 7,
    "night_saved_volume": -1,  # (internal) the daytime volume kept while it is night
    "volume": 6,  # 0-10, for everything Buddy plays
    "radio_keep_awake_minutes": 10,  # quiet this long: the desk unit plays a tone too high to hear; 0 = never
    "device_mic_shift": 14,  # desk unit mic loudness: lower = louder (each step doubles it)
    "device_token": "",
}

SECRET_KEYS = ("ELEVENLABS_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY", "STUDY_SYNC_KEY", "GMAIL_APP_PASSWORD",
               "TWILIO_AUTH_TOKEN", "GOOGLE_MAPS_KEY")

# No request runs longer than this: after an hour it's cancelled and cleaned up, whatever it was doing.
MAX_REQUEST_SECONDS = 60 * 60

RETIRED_SECRETS: tuple = ()  # old keys dropped when settings load, and gone from the file at the next save


class Settings:
    def __init__(self, data_dir: Path = DATA_DIR):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._path = self.data_dir / "settings.json"
        self._secrets_path = self.data_dir / "secrets.json"
        self._lock = threading.RLock()
        self._values = copy.deepcopy(DEFAULTS)
        self._secrets: dict[str, str] = {}
        self._listeners: list = []
        self._temporary: dict[str, Any] = {}  # overrides that last until Buddy restarts (never written to disk)
        self._load()

    def _load(self) -> None:
        for path, target in ((self._path, self._values), (self._secrets_path, self._secrets)):
            if path.exists():
                try:
                    stored = json.loads(path.read_text())
                except json.JSONDecodeError:
                    continue
                for k, v in stored.items():
                    if (target is self._secrets and k not in RETIRED_SECRETS) or k in DEFAULTS:
                        target[k] = v
                if target is self._values and int(stored.get("settings_version", 1)) < 2:
                    # Version 2: a proper back-and-forth. Buddy keeps listening after every answer, and only
                    # "hey buddy" cuts it off (talking over it let its own voice stop it).
                    target.update({"follow_up": "always", "barge_in": False, "settings_version": 2})
                if target is self._values and int(target.get("settings_version", 1)) < 3:
                    # Version 3: a calmer voice (it was too quick to follow) and a little more sound
                    # collected before speaking, so streamed answers don't stop and start.
                    if float(target.get("voice_speed", 1.0)) >= 1.0:
                        target["voice_speed"] = 0.9
                    target["play_hold_ms"] = max(int(target.get("play_hold_ms", 200)), 350)
                    target["settings_version"] = 3
                if target is self._values and int(target.get("settings_version", 1)) < 4:
                    # Version 4: the pause that ends your turn comes down to the newer default, if it was the old one.
                    if int(target.get("end_of_speech_ms", 600)) == 800:
                        target["end_of_speech_ms"] = 600
                    target["settings_version"] = 4
                if target is self._values and int(target.get("settings_version", 1)) < 5:
                    # Version 5: patient listening for long sentences. The old 15 s hard cut becomes a 120 s safety stop.
                    if int(target.get("max_listen_s", 15)) == 15:
                        target["max_listen_s"] = 120
                    target["settings_version"] = 5
                if target is self._values and int(target.get("settings_version", 1)) < 6:
                    # Version 6 (Buddy 2, Plan A): the mic reopens after an answer only when Buddy asked a question.
                    # Listening after every answer made it answer the family's chat in the evenings.
                    if target.get("follow_up") == "always":
                        target["follow_up"] = "questions"
                    target["settings_version"] = 6

    def __getitem__(self, key: str) -> Any:
        with self._lock:
            return self._temporary[key] if key in self._temporary else self._values[key]

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._temporary[key] if key in self._temporary else self._values.get(key, default)

    def set_temporary(self, key: str, value: Any = None, on: bool = True) -> None:
        """Override a setting for now only: it is never saved, so a restart puts it back (test mode uses this)."""
        with self._lock:
            if on:
                self._temporary[key] = value
            else:
                self._temporary.pop(key, None)

    def is_temporary(self, key: str) -> bool:
        with self._lock:
            return key in self._temporary

    def all(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._values)

    def update(self, changes: dict[str, Any]) -> dict[str, Any]:
        applied = {}
        with self._lock:
            for k, v in changes.items():
                if k not in DEFAULTS:
                    continue
                default = DEFAULTS[k]
                if isinstance(default, bool):
                    v = bool(v)
                elif isinstance(default, float):
                    v = float(v)
                elif isinstance(default, int):
                    v = int(v)
                elif k == "voices":
                    v = [{"name": str(x.get("name", "")).strip()[:40], "id": str(x.get("id", "")).strip()[:64]}
                         for x in (v or []) if isinstance(x, dict)][:8]
                elif isinstance(default, list) and isinstance(v, str):
                    v = [s.strip() for s in v.split(",") if s.strip()]
                self._values[k] = v
                applied[k] = v
            self._path.write_text(json.dumps(
                {k: v for k, v in self._values.items() if v != DEFAULTS[k]}, indent=2))
        for fn in list(self._listeners):
            fn(applied)
        return applied

    def on_change(self, fn) -> None:
        self._listeners.append(fn)

    def secret(self, name: str) -> str:
        env = os.environ.get(name, "").strip()
        if env:
            return env
        with self._lock:
            return self._secrets.get(name, "").strip()

    def set_secret(self, name: str, value: str) -> None:
        if name not in SECRET_KEYS:
            raise KeyError(name)
        with self._lock:
            if value:
                self._secrets[name] = value.strip()
            else:
                self._secrets.pop(name, None)
            self._secrets_path.write_text(json.dumps(self._secrets, indent=2))
            try:
                os.chmod(self._secrets_path, 0o600)
            except OSError:
                pass
        for fn in list(self._listeners):
            fn({name: "***"})

    def secret_status(self) -> dict[str, dict[str, Any]]:
        out = {}
        for name in SECRET_KEYS:
            source = "env" if os.environ.get(name, "").strip() else (
                "saved" if self._secrets.get(name) else "missing")
            out[name] = {"set": source != "missing", "source": source}
        return out
