#!/usr/bin/env bash
# Go back to the last kept version of Buddy's code (see buddy/releases.py), then restart Buddy.
# Your data, keys, voices and models are never touched. Run it again to undo.
cd "$(dirname "$0")/.." || exit 1
DEST="$(pwd)"
python3 "$DEST/server/buddy/releases.py" rollback "$DEST" || exit 1
source "$DEST/server/_env.sh"
buddy_stop_old || exit 1
if [ -f "$HOME/Library/LaunchAgents/com.buddy.server.plist" ]; then
  "$DEST/server/autostart.sh" on
else
  cd "$DEST/server" && nohup ./run.sh </dev/null >> data/buddy.log 2>&1 &
fi
echo "Buddy is back on the earlier version."
