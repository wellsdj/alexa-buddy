# Buddy: notes for Claude

Buddy is a voice assistant: a FastAPI server on the Mac (`server/`) and an ESP32-S3 desk unit (`firmware/`).
The person building it is experienced with laptop and cloud code (Claude Code, Vercel) but new to small boards.
Explain board constraints in plain words, and warn them early when a change gets close to a limit.

## Before changing anything in `firmware/`
Read `firmware/LIMITS.md`. When the user describes a light on the desk unit, look it up in `firmware/LIGHTS.md`
(and check `/api/board_health` for the reason). If a change alters the lights, update `LIGHTS.md` too.
Then, for every change:
- **Memory:** any buffer of 4 KB or more gets a row in `firmware/buddy/memory_plan.h` and is allocated through
  `firmware/buddy/mem.h` (`memBig` for big things, in PSRAM). No `malloc`, `new[]`, `xStreamBufferCreate` or big
  arrays in `buddy_main.cpp`. New tasks get a `FAST` stack row.
- **CPU:** audio work stays well inside its 20 ms block; `loop()` never waits; nothing spins. Heavy work goes to
  the server on the Mac.
- **Storage:** settings in NVS (rarely written), bulky data on the SD card. Never move the `nvs` partition.
- **Say what it costs.** In your reply, give the change's memory, CPU and storage cost, and how much of each
  budget is left. If any budget passes 75%, say so plainly and suggest what to move.

## The check-up
`~/Buddy check-up.md` holds the user's own list of what to fix and Buddy's daily check. When asked to work on Buddy
or "the check-up", read it first, tick off (`- [x]`) what you finish, and never copy it into the repo.

## The current plan
`~/Buddy master plan.md` (private, in the home folder, never copied into the repo) is the working plan ("Flow", five
phases, 22 Dec 2026: take away before adding). `~/Buddy plan S.md` (private too) is the one before it: who Buddy is, the
rules, what's going wrong in the real chats, and Plan S ("Smooth Buddy") phase by phase. Read it first when asked to
carry on with Buddy. Older plans are in `~/Buddy plans.md`.

## Map of the server (`server/buddy/`)
- `hub.py`: the main loop: listening, wake, turns, streaming, follow-ups, barge-in, `announce`.
- `brain.py`: routes a line: built-in rules (`intents.py`) → skills (`skills/*.py`) → Claude (`claude.py`, `llm.py`).
- Ears: `stt.py` (Parakeet Unified; `Heard.unsure`: the words it doubted), `unclear.py` (guess a misheard word, or ask for just the missing bit), `wakeword.py`, `wakeguard.py` (wake decisions), `voiceid.py`, `vad.py`.
- Mouth: `tts.py` (ElevenLabs with a daily credit share, the free Piper voice as backup; `credits.py` learns the real price per character from the account), `floor.py` (who talks when).
- Music: `spotify.py` (Web API search/control), `spotify_speaker.py` (taps the Mac Spotify app's sound and pumps it to
  the desk unit), `song_pick.py` (which search result was asked for: the title must match, never just "related"; no network),
  `music.py` (music folder), `free_music.py`.
- Knowing itself: `selfknow.py`, `version.py`. Memory: `memory.py`. Replay of real lines: `replay.py`.
- The running copy is `~/Buddy` (made by `install.sh`); its live data (chats, timings, wake log, settings, secrets) is
  in `~/Buddy/server/data/`. Never print secrets or commit anything from there.
- Release: commit on a branch, then `server/tools/release.sh` (the gate): all tests, the replay with no unexplained
  differences (`--approve-replay` once you've explained them), merge to main + push, and install only while Buddy is idle
  (`--install-only` later if it was busy). Never install by hand. Rolling back: "go back to the last version", `POST
  /api/rollback` or `server/rollback.sh` (the installer keeps the code it replaces: `buddy/releases.py`).
- Seeing why: `/turns` (the black box: heard, route, reason, timings, said, and a 👎 that files into the check-up),
  `/api/scorecard` (this week vs last), `/api/selfcheck` (the 3am look-over: `selfcheck.py`), `/sounds` and `/misheard`.
- Plan S 7: `night.py` (quieter at night, put back in the morning), `listening_days.py` ("what did we listen to yesterday"), Spotify
  extras in `spotify.py` / `skills/music.py` (play next, likes, history, a song by its words: likes and history need a Spotify re-link).
- Flow (22 Dec 2026): `headstart.py` (Claude begins on the early words, used only if the question is the same), `brain._mine`
  (nothing is done until "was that for me?" says yes), `mouth.stay_nearby` (3 minutes without "hey buddy" for a known voice),
  `earshot.py` ("did you hear that?", memory only), `intents.told_to` (a rule acts only on a real command),
  `brain.HARD` (what Sonnet answers), `honesty.promise` ("I'm checking" must be true), `skills/convert.py`. The tools and the
  fixed prompt never change between turns, and anything that does goes in `<context>`: that's what keeps answers fast.
- Reminders and nights: `reminders.py` (his own sound, every 5 minutes for half an hour, then "you missed the one you set on ..." after
  the next task), `night.py` (the volume climbs back one step every half hour in the morning).
- Tasks first (22 Dec 2026): `wanted.py` keeps what he asked for and hasn't got (alarms, reminders, Spotify, messages, lists, look-ups):
  closed only by the tool that really did it or "never mind", brought back after a distraction (`hub._come_back`, twice at most),
  told to Claude in `<context>` only while open, and `joined()` puts his two halves together so a built-in rule does it at once.
  `intents.other_song`: "no wait, make it Blur". The hard test: `-m bench.run --hard` (`bench/hard.py`). Sonnet for everything was
  tried on it: no smarter overall (71 v 69) and 0.4 s slower, so Haiku stays the usual one.
- Looking things up (23 Dec 2026): `research.py` remembers what was looked up and everything he asked of it. A line that changes it ("one in
  central London", "look deeper") must search again before a word is said (`brain._tool_loop`, `honesty.ClaimGate.wait_for_tool`); a question about
  what was found is answered from it. Answers are two short sentences (`research.SHORT`, cut at three). A streamed answer is never fact-checked
  after it's said: "Actually, I've double-checked that" is gone for good.
- Somewhere to go (23 Dec 2026): `places.py`. A look-up about places asks Google Maps first (their service for AI assistants, key `GOOGLE_MAPS_KEY`,
  a free Maps Demo Key: 100 a day), then Claude compares at least five on the web and picks. Slow on purpose. Three searches at most (`SEARCHES`: six cost 22 cents). Google gets only the search words,
  never what he said or where he is; it must say now and then that answers can include Google Maps, and `/turns` lists the sources. No key: web only.
- Holding on to the goal (23 Dec 2026): `goal.py`. Once he pushes back ("you said that already", "no, I want..."), Sonnet answers and `<context>`
  lists everything he has asked for in this chat, all of it still standing, for his next 6 lines. No extra call, nothing stored.
  The whole answer is written before any is said then (`ClaimGate.whole`), so its notes to itself stay unsaid. `--hard --only day-out` replays it.
- "Hey buddy" while it's working (`mouth.working_quietly`, `hang_on`): "Hang on, one sec.", and the answer carries on. "Never mind" or "stop" after it drops it.
- "Was that for me?" for a follow-up: a plain command in his voice isn't asked about (`hub._plain_command`); otherwise Haiku and
  Sonnet are asked together, Haiku's yes counts, a no is only ever Sonnet's (`hub._soft_judge`).
- The benchmark (`server/bench/`): the real Buddy, made-up conversations, a score out of 100 (50 right, 30 speed, 20 manner). Run it
  before and after changing how Buddy hears, answers or times things: `cd server && ~/Buddy/server/.venv/bin/python -m bench.run --show`.
  It replays recorded Claude replies, so it's free; `--live 0.50` lets it spend up to 50 cents re-recording (any change to the prompt
  or tools needs that: batch them). `--save "note"` keeps the score. Recordings live in `~/Buddy/server/data/bench/`, never in the repo.
- Also: `echo.py` (takes Buddy's own sound out of the mic), `echo_live.py` (the same as it comes in, always learning: "hey buddy" over music), `forbuddy.py` (is it for Buddy?), `vocab.py` / `misheard.py`
  (his own words and fixes), `soundset.py` (the cue sounds), `reword.py` (Groq varies simple replies, facts checked).

## House rules
- When a bug is fixed, add a test for it (server: `server/tests/`; board: `server/tests/test_firmware_rules.py`).
- Run the tests: `cd server && python3 -m pytest -q` (all must pass).
- The version number in `server/buddy/version.py` STAYS at 2.0 (Buddy 2) until the user says otherwise (their instruction,
  Dec 2026: "no more v2.1, just keep at v2 until I say"). Don't bump it. Buddy says it when asked "what version number are you
  on?" and `/api/status` shows it. (It is separate from the board's `FW_VERSION`.)
- Changing how Buddy hears, routes or answers? Also replay the user's real lines (`server/buddy/replay.py`) against
  the approved run, and explain every difference: `cd ~/Buddy/server && .venv/bin/python -m buddy.replay`, then
  `--save` once they're all meant. The lines are private: never copy them into the repo.
- Anything Buddy says that isn't the answer to what was just said goes through `hub.announce` (the queue in
  `server/buddy/floor.py`), never `session.speak`, so nothing talks over anything else. Never await it inside a turn.
- What Buddy can do lives in `server/buddy/skills/`, one file per area: its tool definitions, `tool_<name>` and
  `intent_<name>`. Put a new ability there, not in `brain.py`.
- Board changes: bump `FW_VERSION` in `firmware/buddy/buddy_main.cpp`, build with `firmware/build.sh` (never by
  hand: it sets PSRAM, the 16 MB flash and the partitions), and commit `firmware/prebuilt/` with the source.
- After flashing, check the board log (`[mem]`, `[cpu]` lines) and `curl -s localhost:8000/api/board_health`.
- Commit at meaningful points so the history tells the story.
- Explain things to the user in plain, short steps.
