#!/usr/bin/env bash
# The release gate (Plan S phase 5). Nothing reaches Buddy unless ALL of these pass, in order:
#   1. you are on a work branch (not main) with nothing uncommitted in tracked files
#   2. every test passes (the journey tests are among them)
#   3. the replay of your real lines shows no unexplained differences
#   4. it merges into main without a merge commit, and pushes
#   5. Buddy is idle (no chat in the last 10 minutes, nothing playing): only then does the installer run
#   6. after the install, Buddy answers, says it is version 2.0's, and the desk unit reports healthy
# Usage:  server/tools/release.sh               (the gate, then merge, push and install if Buddy is idle)
#         server/tools/release.sh --approve-replay   (I have read every replay difference and each one is meant)
#         server/tools/release.sh --install-only     (already pushed: install now, if idle)
set -u
cd "$(dirname "$0")/../.." || exit 1
REPO="$(pwd)"
BUDDY_HOME="${BUDDY_HOME:-$HOME/Buddy}"
PY="$BUDDY_HOME/server/.venv/bin/python"
PORT="${BUDDY_PORT:-8000}"
APPROVE=0; INSTALL_ONLY=0
for a in "$@"; do
  [ "$a" = "--approve-replay" ] && APPROVE=1
  [ "$a" = "--install-only" ] && INSTALL_ONLY=1
done
say() { printf '\n== %s\n' "$*"; }
stop() { printf '\nSTOPPED: %s\n' "$*"; exit 1; }

idle() {
  local st last
  st="$(curl -fs "http://127.0.0.1:$PORT/api/status")" || { echo "Buddy isn't answering"; return 0; }
  echo "$st" | "$PY" -c '
import json, sys
d = json.load(sys.stdin)
busy = [s for s in d.get("sessions", []) if s.get("state") not in ("idle", None)]
music = d.get("music", {}) or {}
sys.exit(1 if busy or music.get("playing") or (music.get("spotify") or {}).get("active") else 0)
' || return 1
  last="$(tail -n 1 "$BUDDY_HOME/server/data/chats.jsonl" 2>/dev/null | "$PY" -c "import json,sys,time; print(int(time.time()-json.loads(sys.stdin.read())['t']))" 2>/dev/null || echo 999999)"
  [ "$last" -gt 600 ]
}

install_now() {
  say "Buddy is idle: installing"
  curl -fsSL https://raw.githubusercontent.com/wellsdj/alexa-buddy/main/install.sh | bash || stop "the installer failed (it puts the last version back by itself)"
  sleep 8
  curl -fs "http://127.0.0.1:$PORT/api/status" | grep -q '"version": *"2.0"\|"version":"2.0"' || stop "Buddy isn't answering as version 2.0 after the install: run server/rollback.sh"
  curl -fs "http://127.0.0.1:$PORT/api/board_health" | grep -q '"ok": *true' || echo "NOTE: the desk unit isn't reporting healthy (it may just be off)"
  echo "$(date '+%F %T') installed $(git rev-parse --short HEAD)" >> "$BUDDY_HOME/server/data/releases.log"
  say "Installed and answering."
}

if [ "$INSTALL_ONLY" = 1 ]; then
  idle && install_now || stop "Buddy isn't idle: try again later (nothing was changed)"
  exit 0
fi

say "1. branch and tree"
BRANCH="$(git rev-parse --abbrev-ref HEAD)"
[ "$BRANCH" != "main" ] || stop "you're on main: work on a branch, then run this"
git diff --quiet && git diff --cached --quiet || stop "there are uncommitted changes in tracked files: commit them first"

say "2. every test, in four parts at once (about 2 minutes)"
all_tests() {
  local out pids="" ok=0 i pid
  out="$(mktemp -d)"
  for i in 0 1 2 3; do
    # shellcheck disable=SC2046
    "$PY" -m pytest -q -p no:cacheprovider $(ls tests/test_*.py | awk "NR%4==$i") >"$out/$i.txt" 2>&1 &
    pids="$pids $!"
  done
  for pid in $pids; do wait "$pid" || ok=1; done  # a part that fails, or crashes, fails the lot
  grep -h '^FAILED\|^ERROR\|^Fatal' "$out"/*.txt
  for i in 0 1 2 3; do tail -n 1 "$out/$i.txt"; done
  return $ok
}
( cd server && all_tests ) || stop "tests failed: nothing was released"

say "3. replay of your real lines"
( cd server && BUDDY_DATA_DIR="$BUDDY_HOME/server/data" "$PY" -m buddy.replay )
if [ $? -ne 0 ]; then
  if [ "$APPROVE" = 1 ]; then
    ( cd server && BUDDY_DATA_DIR="$BUDDY_HOME/server/data" "$PY" -m buddy.replay --save ) >/dev/null
    echo "Differences approved by you (--approve-replay): saved as the new baseline."
  else
    stop "the replay shows differences (above). Explain each one, then run again with --approve-replay"
  fi
fi

say "4. merge into main and push"
git checkout -q main && git merge --ff-only "$BRANCH" -q && git push -q origin main || { git checkout -q "$BRANCH"; stop "couldn't merge or push"; }
git checkout -q "$BRANCH"

say "5. install, only if Buddy is idle"
if idle; then install_now; else echo "Buddy is busy. It's pushed; install later with: server/tools/release.sh --install-only"; fi
