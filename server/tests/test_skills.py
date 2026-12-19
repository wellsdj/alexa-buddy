"""Stage 3: each ability is its own block (buddy/skills/), and one breaking doesn't take the others with it."""
import re
import asyncio

from buddy import brain as brain_mod
from buddy import skills
from buddy.brain import Conversation
from tests.test_conversation import make_brain

run = asyncio.run


def test_every_tool_and_quick_command_has_exactly_one_skill():
    names = [t["function"]["name"] for t in skills.TOOLS]
    owned = [t["function"]["name"] for s in skills.ALL for t in s.TOOLS]
    assert sorted(names) == sorted(owned) and len(set(owned)) == len(owned)
    assert brain_mod.CHECK_TOOLS | brain_mod.ACTION_TOOLS <= set(names)
    for n in names:
        if n not in ("go_quiet", "drop_topic"):  # the tool loop handles these two itself
            assert hasattr(skills.Skills, f"tool_{n}"), n
    methods = [m for s in skills.ALL for m in vars(s) if m.startswith(("tool_", "intent_"))]
    assert len(methods) == len(set(methods))


def test_a_broken_skill_says_so_and_the_others_carry_on(settings, apis, claude):
    brain = make_brain(settings, apis, claude)

    async def boom(*a, **k):
        raise RuntimeError("broken")
    brain.tool_music = brain.intent_music = boom
    result, confirm, acts = run(brain._run_tool("music", {"action": "play"}, Conversation(), {}))
    assert result == "error: music isn't working just now (RuntimeError)" and not confirm and not acts
    assert run(brain.handle("play parklife", Conversation())).text == "Sorry, that part of me isn't working just now."
    assert re.search(r"\d+(:\d\d)? (AM|PM)|midnight|noon", run(brain.handle("what time is it", Conversation())).text)
    result, _, _ = run(brain._run_tool("set_timer", {"seconds": 60}, Conversation(), {}))
    assert result.startswith("ok id=")
    assert run(brain._run_tool("nonsense", {}, Conversation(), {}))[0] == "error: unknown tool nonsense"
