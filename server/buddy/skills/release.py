"""Going back to the last version: "hey buddy, go back to the last version" (Plan S phase 5).

The installer keeps the code it replaces (releases.py). This puts the newest copy back and restarts Buddy, about a
minute in all. Nothing is deleted from your data, and "go back" again undoes it.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from .. import intents, releases
from .base import Reply

HOME_DIR = Path(__file__).resolve().parents[3]  # ~/Buddy (the folder with server/ and install.sh in it)


def start_rollback(data_dir: Path, delay_s: float = 6.0, home: Path | None = None) -> bool:
    """Run server/rollback.sh on its own, a few seconds from now (so the answer is said first), because it restarts
    this server. False when there is nothing kept to go back to."""
    home = Path(home or HOME_DIR)
    if not releases.list_releases(home):
        return False
    log_path = Path(data_dir) / "update.log"
    cmd = f"sleep {delay_s}; BUDDY_NO_BROWSER=1 bash '{home}/server/rollback.sh' > '{log_path}' 2>&1"
    subprocess.Popen(["/bin/bash", "-c", cmd], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


class ReleaseSkill:
    TOOLS: list = []

    async def intent_rollback(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        hook = getattr(self, "rollback_fn", None)  # the hub's, so it is also recorded
        if hook is None:
            return Reply("I can't go back from here.", intent="rollback")
        if not hook():
            return Reply("There's no earlier version kept, so I'm staying as I am.", intent="rollback")
        return Reply("Okay, going back to the last version. Give me about a minute.", intent="rollback")
