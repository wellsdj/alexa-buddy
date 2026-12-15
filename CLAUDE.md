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

## House rules
- When a bug is fixed, add a test for it (server: `server/tests/`; board: `server/tests/test_firmware_rules.py`).
- Run the tests: `cd server && python3 -m pytest -q` (all must pass).
- Every change to Buddy bumps the version number in `server/buddy/version.py` (0.0, 0.1, 0.2 ... 0.9, 1.0). Buddy says it
  when asked "what version number are you on?" ("update number" works too) and `/api/status` shows it. End every reply
  about changes by telling the user the number, so they can check it with Buddy. (It is separate from the board's `FW_VERSION`.)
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
