"""A few safe things Buddy can do on the Mac it runs on (sci-fi mode). Nothing here deletes, quits, types,
or needs a permission prompt; commands are run without a shell."""
from __future__ import annotations

import asyncio
import re
import shutil
import sys

APP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .+&'()-]{0,59}")
URL = re.compile(r"https?://[^\s\"'<>]{3,300}")


async def run(args: list[str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, "it didn't answer"
    return proc.returncode or 0, out.decode(errors="replace").strip()


async def do(action: str, name: str = "", level: int | None = None, runner=None) -> str:
    """What happened, in words."""
    if runner is None and sys.platform != "darwin":
        return "I can only do that when I'm running on a Mac."
    runner = runner or run
    name = name.strip()
    if action == "open_app":
        if not APP_NAME.fullmatch(name):
            return "That doesn't look like the name of an app."
        code, _ = await runner(["/usr/bin/open", "-a", name])
        return f"Opening {name}." if code == 0 else f"I couldn't find an app called {name}."
    if action == "open_website":
        url = name if "://" in name else f"https://{name}"
        if not URL.fullmatch(url) or "." not in url:
            return "I need the website's address for that."
        code, _ = await runner(["/usr/bin/open", url])
        return "It's up on your Mac." if code == 0 else "The Mac wouldn't open it."
    if action in ("volume", "mute", "unmute"):
        if action == "volume":
            if level is None:
                return "How loud, from nought to a hundred?"
            level = max(0, min(100, int(level)))
            script, done = f"set volume output volume {level}", f"Mac volume {level}."
        else:
            script = f"set volume {'with' if action == 'mute' else 'without'} output muted"
            done = "Mac muted." if action == "mute" else "Mac unmuted."
        code, _ = await runner(["/usr/bin/osascript", "-e", script])
        return done if code == 0 else "The Mac wouldn't change its volume."
    if action == "sleep_screen":
        code, _ = await runner(["/usr/bin/pmset", "displaysleepnow"])
        return "Screen off." if code == 0 else "The screen wouldn't turn off."
    if action == "battery":
        code, out = await runner(["/usr/bin/pmset", "-g", "batt"])
        m = re.search(r"(\d+)%;\s*([a-zA-Z ]+)", out)
        if code or not m:
            return "I can't read the battery."
        return f"The Mac's on {m.group(1)} percent, {m.group(2).strip()}."
    if action == "storage":
        return f"The Mac has {shutil.disk_usage('/').free // 10**9} gigabytes free."
    return "I can't do that on the Mac yet."
