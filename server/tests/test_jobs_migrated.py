"""1.3: the old background jobs (research, plan my day) run on the same board as commands: one record, one status."""
import asyncio
from types import SimpleNamespace

from buddy.brain import Conversation
from buddy.scifi import Jobs
from tests.test_claude import make_brain


def run(coro):
    return asyncio.run(coro)


def setup(settings, apis, claude, gate=None, fail=False):
    brain = make_brain(settings, apis, claude)
    said = []

    async def later(text, listen):
        said.append((text, listen))

    async def chat(messages, **kw):
        if gate:
            await gate.wait()
        if fail:
            raise RuntimeError("boom")
        return SimpleNamespace(content="Octopuses have three hearts.", tool_calls=[])
    brain.say_later, brain.llm.chat = later, chat
    return brain, said


def test_a_background_job_is_a_job_on_the_board_with_one_status(settings, apis, claude):
    async def go():
        gate = asyncio.Event()
        brain, said = setup(settings, apis, claude, gate)
        jobs = Jobs(brain)
        assert jobs.start("the octopus facts", "find out", ask="Want more?")
        job = brain.board.latest()
        assert job["status"] == "running" and job["steps"][0]["think"] == "find out"
        # the same question works for research and for commands: answered from the one record, free
        reply = await brain.handle("what are you doing", Conversation())
        assert "the octopus facts: running. Step 1 of 1" in reply.text and not claude.requests
        gate.set()
        await brain.board.tasks[job["id"]]
        assert job["status"] == "done"
        assert said == [("I've done the octopus facts. Octopuses have three hearts. Want more?", True)]
    run(go())


def test_the_stop_words_stop_a_research_job_too(settings, apis, claude):
    async def go():
        brain, said = setup(settings, apis, claude, asyncio.Event())
        jobs = Jobs(brain)
        jobs.start("slow thing", "x")
        job = brain.board.latest()
        reply = await brain.handle("stop the job", Conversation())
        await asyncio.sleep(0)
        assert reply.text == "Stopped." and job["status"] == "stopped" and not said
        assert jobs.status() == "Nothing's on the go."
    run(go())


def test_a_research_job_that_fails_says_sorry_and_is_failed_not_stuck(settings, apis, claude):
    async def go():
        brain, said = setup(settings, apis, claude, fail=True)
        jobs = Jobs(brain)
        jobs.start("the revision plan", "x")
        job = brain.board.latest()
        await brain.board.tasks[job["id"]]
        assert job["status"] == "failed" and said == [("Sorry, I couldn't finish the revision plan. Ask me again?", False)]
    run(go())


def test_two_at_once_counts_across_commands_and_research(settings, apis, claude, tmp_path):
    async def go():
        brain, said = setup(settings, apis, claude, asyncio.Event())
        brain.board.root = tmp_path
        jobs = Jobs(brain)
        assert jobs.start("one", "x") and jobs.start("two", "x") and not jobs.start("three", "x")
        r, say, _ = await brain.tool_job({"action": "start", "goal": "look", "steps": [{"text": "ls", "command": "ls"}]}, Conversation(), {})
        assert r.startswith("refused") and "two jobs" in say
        jobs.stop()
    run(go())
