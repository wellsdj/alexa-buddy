"""Web jobs: several at once in their own tabs, getting past small hurdles by sight, the two-minute "still going"
check that doesn't pause the job, and remembering how a job was done. No real browser and no internet: the tab
and Claude are both pretend."""
import asyncio
import json
from types import SimpleNamespace

from buddy import online
from buddy.online import Job, OnlineAgent


class FakeTab:
    """A pretend tab: remembers what was done to it."""
    visible = True
    _ctx = None

    def __init__(self, under=None, focused=None):
        self.page = SimpleNamespace(url="https://courts.example/book")
        self.did = []
        self._under = under
        self._focused = focused
        self.front = False

    async def start(self):
        pass

    async def close(self):
        self.did.append("closed")

    async def look(self):
        return "Page: Courts\nAddress: https://courts.example/book\n\nWhat's on the page:\nCourts\n\nThings you can click or type into:\n"

    async def open(self, url):
        self.did.append(f"open {url}")

    async def photo(self):
        return "cGhvdG8="

    async def under(self, x, y):
        return self._under

    async def focused(self):
        return self._focused

    async def click_at(self, x, y):
        self.did.append(f"click_at {x:.0f},{y:.0f}")

    async def hover_at(self, x, y):
        self.did.append("hover")

    async def type_keys(self, text, enter=False):
        self.did.append(f"keys {text}")

    async def press(self, key):
        self.did.append(f"press {key}")

    async def to_front(self):
        self.front = True


class Agent(OnlineAgent):
    """Every job gets a pretend tab of its own."""
    def __init__(self, settings, llm, tab=None):
        super().__init__(settings, llm, FakeTab())
        self.tabs, self._tab = [], tab

    async def _open_tab(self, job):
        self.tabs.append(self._tab or FakeTab())
        return self.tabs[-1]


def call(name, **args):
    c = {"id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
    return SimpleNamespace(tool_calls=[c], content="", assistant_message={"role": "assistant", "content": "", "tool_calls": [c]})


class Script:
    """Pretend Claude: plays back tool calls in order, keeping what it was sent."""
    def __init__(self, *calls):
        self.calls, self.sent = list(calls), []

    async def chat(self, messages, **kw):
        self.sent.append([dict(m) for m in messages])
        return self.calls.pop(0)


class Gated:
    """Pretend Claude that holds every job until it's let go, then finishes it."""
    def __init__(self):
        self.gates, self.started = {}, []

    async def chat(self, messages, **kw):
        task = messages[1]["content"].split("\n")[0]
        if task not in self.gates:
            self.started.append(task)
            self.gates[task] = asyncio.Event()
        await self.gates[task].wait()
        return call("finish", summary=f"did {task}", how="1. open courts.example")


SET = {"online_on": True, "online_show_browser": False, "online_checkin_s": 0}


def test_jobs_run_at_the_same_time_each_in_its_own_tab_and_extra_ones_are_lined_up():
    async def go():
        llm = Gated()
        agent = Agent(SET, llm)
        got = [agent.start(f"job {n}") for n in "abcd"]
        assert got[:3] == ["started"] * 3 and got[3].startswith("lined up")
        await asyncio.sleep(0.05)
        assert len(llm.started) == 3 and len(agent.tabs) == 3  # three going together, not one after another
        assert len({id(j.tab) for j in agent.jobs}) == 3 and agent.busy
        assert agent.start("job a") .startswith("Already doing exactly that")
        llm.gates["The job: job a"].set()  # one finishes: the lined-up one starts by itself
        await asyncio.sleep(0.05)
        assert "The job: job d" in llm.started
        for g in llm.gates.values():
            g.set()
        await asyncio.sleep(0.05)
        assert not agent.busy and [j.status for j in agent.history] == ["done"] * 4
    asyncio.run(go())


def test_stop_cancels_every_job_and_the_lined_up_ones():
    async def go():
        agent = Agent(SET, Gated())
        for n in "abcd":
            agent.start(f"job {n}")
        await asyncio.sleep(0.02)
        assert agent.stop().startswith("stopped: job a; job b; job c; job d")
        await asyncio.sleep(0.02)
        assert not agent.busy and all(j.stopped_by_user for j in agent.history)
    asyncio.run(go())


def test_only_one_job_asks_at_a_time_and_the_answer_goes_to_the_one_that_asked():
    async def go():
        asked = []

        class Asks:
            async def chat(self, messages, **kw):
                task = messages[1]["content"].split("\n")[0][9:]
                if messages[-1]["role"] == "tool":
                    return call("finish", summary=f"{task}: {messages[-1]['content']}")
                return call("ask_user", question=f"which time for {task}?")

        agent = Agent(SET, Asks())

        async def say(text, listen):
            if listen:  # a question (results are said too, without listening)
                asked.append(text)
        agent.say = say
        agent.start("tennis")
        agent.start("pizza")
        await asyncio.sleep(0.05)
        assert len(asked) == 1 and agent.waiting  # the second question waits its turn
        agent.answer("six")
        await asyncio.sleep(0.05)
        assert len(asked) == 2
        agent.answer("seven")
        await asyncio.sleep(0.05)
        results = sorted(j.result for j in agent.history)
        assert results == ['pizza: They said: "seven"', 'tennis: They said: "six"']
    asyncio.run(go())


def test_giving_up_at_a_hurdle_is_sent_back_twice_before_it_is_accepted():
    async def go():
        llm = Script(call("finish", summary="a pop-up was in the way", success=False),
                     call("finish", summary="still stuck", success=False),
                     call("finish", summary="really can't", success=False))
        agent = Agent(SET, llm)
        agent.start("book a court")
        await agent.job.task_handle
        j = agent.job
        assert j.status == "failed" and j.pushes == 2 and j.result == "really can't"
        back = llm.sent[1][-1]["content"]
        assert back.startswith("Don't give up yet") and "see" in back and "click_at" in back
    asyncio.run(go())


def test_a_no_from_you_is_accepted_straight_away():
    async def go():
        llm = Script(call("ask_user", question="Court 2 at six for 8 pounds: shall I book it?", final=True),
                     call("finish", summary="not booked", success=False))
        agent = Agent(SET, llm)

        async def say(text, listen):
            asyncio.get_running_loop().call_later(0.01, agent.answer, "no thanks")
        agent.say = say
        agent.start("book a court")
        await agent.job.task_handle
        assert agent.job.status == "failed" and agent.job.pushes == 0
    asyncio.run(go())


def test_a_photo_of_the_page_reaches_claude_and_old_photos_are_dropped():
    from buddy.claude import convert_messages

    async def go():
        llm = Script(call("see"), call("see"), call("see"), call("click_at", x=300, y=200), call("finish", summary="done"))
        tab = FakeTab(under={"label": "Next week", "kind": "a", "meta": ""})
        agent = Agent(SET, llm, tab)
        agent.start("check the courts")
        await agent.job.task_handle
        assert "click_at 300,200" in tab.did and agent.job.status == "done"
        first = llm.sent[1][-1]
        assert first["image"] == "cGhvdG8=" and first["content"].startswith("Photo:")
        _, msgs = convert_messages(llm.sent[1])
        block = msgs[-1]["content"][0]["content"]
        assert block[1] == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "cGhvdG8="}}
        assert sum(1 for m in llm.sent[-1] if m.get("image")) == 2  # three taken, the last two kept
    asyncio.run(go())


def test_clicking_a_spot_on_a_book_button_still_needs_your_yes():
    async def go():
        llm = Script(call("click_at", x=500, y=400), call("finish", summary="asked first", success=True))
        tab = FakeTab(under={"label": "Book now", "kind": "button", "meta": ""})
        agent = Agent(SET, llm, tab)
        agent.start("check the courts")
        await agent.job.task_handle
        assert not [d for d in tab.did if d.startswith("click_at")]
        assert "finishes something for real" in llm.sent[1][-1]["content"]
    asyncio.run(go())


def test_typing_by_keyboard_never_goes_into_a_card_box_and_a_password_stays_out_of_the_steps():
    async def go():
        llm = Script(call("type_keys", text="4111111111111111"), call("finish", summary="x"))
        tab = FakeTab(focused={"label": "Card number", "kind": "input:text", "meta": "cc-number"})
        agent = Agent(SET, llm, tab)
        agent.start("pay")
        await agent.job.task_handle
        assert not [d for d in tab.did if d.startswith("keys")]
        llm = Script(call("type_keys", text="hunter2"), call("finish", summary="x", how="typed hunter2 then Next"))
        tab = FakeTab(focused={"label": "", "kind": "input:password", "meta": "password"})
        agent = Agent(SET, llm, tab)
        agent.start("sign in")
        await agent.job.task_handle
        assert "keys hunter2" in tab.did and "hunter2" not in " ".join(agent.job.steps)
    asyncio.run(go())


def test_after_two_minutes_buddy_says_it_is_still_going_and_the_job_carries_on():
    async def go():
        gate = asyncio.Event()

        class Slow:
            async def chat(self, messages, **kw):
                await gate.wait()
                return call("finish", summary="found it")

        agent = Agent(dict(SET, online_checkin_s=0.03), Slow())
        agent.tick_s = 0.01
        told = []

        async def check_in(job):
            told.append(job.status)
        agent.check_in = check_in
        agent.start("find the cheapest train")
        await asyncio.sleep(0.15)
        assert told == ["working"]  # said once
        assert agent.job.status == "working" and agent.busy  # and NOT stopped: still at it
        gate.set()
        await agent.job.task_handle
        assert agent.job.status == "done" and agent.job.result == "found it"
    asyncio.run(go())


def test_answers_to_still_going(settings, apis, claude):
    from buddy.brain import Conversation
    from tests.test_llm_brain import make_brain
    brain = make_brain(settings, apis, claude)
    did = []

    class O:
        busy, waiting = True, False

        def stop(self, job_id=None, asking=False):
            did.append(("stop", job_id))
            return "stopped: x"

        async def show(self, job_id=None):
            did.append(("show", job_id))
            return True
    brain.online = O()

    def say(text):
        conv = Conversation()
        conv.pending = {"intent": "online_checkin", "job": 7}
        return asyncio.run(brain.handle(text, conv)).text

    assert say("keep going") == "Okay, I'll keep going." and did == []
    assert "still going" in say("let me take a look") and did == [("show", 7)]
    assert say("stop the task").startswith("Okay, I've stopped the task") and did[-1] == ("stop", 7)


def test_the_hub_asks_without_stopping_the_job(settings):
    """What Buddy says at two minutes: it's still going, and how to stop it. Nothing is stopped by asking."""
    from buddy.floor import Floor
    from buddy.hub import Hub
    said = []

    class S:
        id, role, state, turn_running = "d", "device", "idle", False

        async def speak(self, text, then_listen=False):
            said.append((text, then_listen))

    async def go():
        hub = Hub(settings)
        unit = S()
        unit.floor = Floor(hub, unit)
        hub.devices = lambda: [unit]

        async def nothing(*a, **k):
            pass
        hub.broadcast_ui = nothing
        job = Job(task="book a tennis court on Saturday\n\nlong notes", id=3)
        await hub.online_checkin(job)
        assert job.status == "working" and hub.conv.pending == {"intent": "online_checkin", "job": 3}
        text, listen = said[0]
        assert "still working on this one: book a tennis court on Saturday" in text and listen
        assert "keep going" in text and "take a look" in text and "stop the task" in text
    asyncio.run(go())


def test_how_a_job_was_done_is_kept_and_given_to_the_next_job_like_it(settings):
    async def go():
        llm = Script(call("finish", summary="Court 4 is free at six", topic="the tennis courts",
                          how="1. Open https://courts.example/book\n2. Press 'Next week'\n3. Read the grid"))
        agent = Agent(settings, llm)
        agent.start("check the tennis courts for Saturday at 6")
        await agent.job.task_handle
        saved = json.loads((settings.data_dir / "online_howto.json").read_text())
        assert len(saved) == 1 and "Press 'Next week'" in saved[0]["how"] and saved[0]["url"] == "https://courts.example/book"

        llm = Script(call("finish", summary="Court 5 is free", how="1. Open https://courts.example/book\n2. Read the grid"))
        agent = Agent(settings, llm)  # a fresh start (as after Buddy is restarted): the notes are still there
        agent.start("check the tennis courts on Sunday at 10")
        await agent.job.task_handle
        first = llm.sent[0][1]["content"]
        assert "Notes from when this worked before" in first and "Press 'Next week'" in first
        saved = json.loads((settings.data_dir / "online_howto.json").read_text())
        assert len(saved) == 1 and saved[0]["times"] == 2  # the same kind of job: one note, kept up to date

        llm = Script(call("finish", summary="ordered"))
        agent = Agent(settings, llm)
        agent.start("order a pizza from the place in town")
        await agent.job.task_handle
        assert "Notes from when this worked" not in llm.sent[0][1]["content"]  # a different job: no wrong notes
        assert len(json.loads((settings.data_dir / "online_howto.json").read_text())) == 2  # nothing is ever dropped
    asyncio.run(go())


def test_a_password_never_gets_into_the_notes_and_clearing_memory_leaves_them(settings):
    from buddy.memory import MemoryStore

    async def go():
        llm = Script(call("type_keys", text="hunter2"), call("finish", summary="in", how="1. Type hunter2\n2. Press Next"))
        agent = Agent(settings, llm, FakeTab(focused={"label": "", "kind": "input:password", "meta": "password"}))
        agent.start("sign in to the club site")
        await agent.job.task_handle
    asyncio.run(go())
    path = settings.data_dir / "online_howto.json"
    assert "hunter2" not in path.read_text() and "(the saved password)" in path.read_text()
    mem = MemoryStore(settings.data_dir / "memory.json")
    mem.add("likes tennis", "likes")
    mem.clear()
    assert json.loads(path.read_text())  # Buddy's memory of you is a different file: the how-to notes stay


def test_limits():
    assert online.MAX_TABS == 3 and online.CHECK_IN_S == 120 and online.MAX_STEPS >= 150
