"""The version number: said out loud when asked ("what version number are you on?") and shown in /api/status.

Every time Buddy is changed, this goes up by one step (0.0, 0.1, 0.2 ... 0.9, 1.0). It is a different number
from the desk unit's software version (FW_VERSION), which only changes when the board is flashed.
"""
UPDATE_NUMBER = "0.2"


def spoken() -> str:
    return UPDATE_NUMBER.replace(".", " point ")
