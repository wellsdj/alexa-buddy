"""The version number: said out loud when asked ("what version number are you on?") and shown in /api/status.

Stays at 2.0 (Buddy 2) until the user says to change it (their instruction, Dec 2026: no more 2.1, 2.2...). It is a different number
from the desk unit's software version (FW_VERSION), which only changes when the board is flashed.
"""
UPDATE_NUMBER = "2.0"


def spoken() -> str:
    return UPDATE_NUMBER.replace(".", " point ")
