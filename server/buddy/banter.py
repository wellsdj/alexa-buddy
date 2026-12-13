"""A bit of British cheek for the replies Buddy makes without Claude (Claude's own humour is in the prompt)."""
from __future__ import annotations

import random

CHANCE = 0.6  # not every time, or it wears thin
BEFORE_MUSIC = ["Excellent choice.", "Oh, go on then.", "Now we're talking.", "Say no more.", "Marvellous.",
                "I've been waiting all day for this.", "Right, shoes off, lights low.", "Very sophisticated of you."]


def music(said: str) -> str:
    if said.startswith(("Playing ", "Shuffling ", "Here's a mix")) and random.random() < CHANCE:
        return f"{random.choice(BEFORE_MUSIC)} {said}"
    return said
