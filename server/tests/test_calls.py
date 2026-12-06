"""Phone calls through Buddy's own phone line (Dec 2026): Twilio rings the number, the sound runs between the
phone and the desk unit's mic and speaker, and Buddy says how the call ended. Nothing is really rung in tests:
Twilio and the tunnel are pretend."""
import asyncio
import base64
import json

import numpy as np

from buddy.brain import Conversation
from buddy.calls import Calls, from_phone, to_phone
from buddy.messaging import Messenger
from tests.test_contacts import FakeTwilio, Ran, brain_with, line_for
from tests.test_llm_brain import run
from tests.test_quiet_wake import setup


async def no_tunnel():
    return "pretend.trycloudflare.com"


def calling(settings, status="ringing"):
    hub, s, ws, spoken = setup(settings, "")
    fake = FakeTwilio()
    fake.status = {"status": status}
    hub.line = line_for(settings, fake)
    hub.calls = Calls(hub, hub.line, tunnel=no_tunnel)
    hub.calls.POLL_S = 0
    sent = []

    async def send_bytes(data):
        sent.append(data)
    ws.send_bytes = send_bytes
    return hub, s, ws, spoken, fake, sent


class FakePhone:
    """Stands in for Twilio's sound connection: plays a script of messages, records what's sent back."""
    def __init__(self, key, messages):
        self.request = type("R", (), {"path": f"/call/{key}"})()
        self.messages, self.sent, self.closed = messages, [], False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for m in self.messages:
            yield json.dumps(m)
            await asyncio.sleep(0.01)

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def close(self):
        self.closed = True


def test_phone_sound_survives_the_trip_both_ways():
    t = np.arange(1600) / 16000
    voice = (8000 * np.sin(2 * np.pi * 300 * t)).astype(np.int16)
    there = to_phone(voice)
    assert len(there) == 800  # half as many samples, one byte each
    back = from_phone(there)
    assert len(back) == 1600 and np.abs(back.astype(int) - voice.astype(int)).mean() < 400
    assert from_phone(to_phone(np.zeros(320, np.int16))).max() == 0  # silence stays silent
    assert to_phone(np.array([32767, 32767, -32768, -32768], np.int16)) == bytes([0x80, 0x00])  # loudest + and -


def test_call_dad_goes_through_the_phone_line_not_the_mac(settings, apis, claude, tmp_path):
    """Dec 2026: "call my Nokia" opened the Mac's Phone app and asked for a Mac permission to press Call."""
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    conv = Conversation()
    assert run(brain.handle("Hey buddy, can you call my dad?", conv)).text == "Call Dad now?"
    r = run(brain.handle("Yes.", conv))
    assert r.text == "Calling Dad." and {"type": "call", "name": "Dad", "phone": "07700900123"} in r.actions
    assert ran.calls == [] and claude.requests == []  # nothing run on the Mac, and no Claude needed


def test_without_a_phone_line_buddy_says_so_instead_of_calling(settings, apis, claude, tmp_path):
    brain = brain_with(settings, apis, claude, tmp_path)
    brain.messenger = Messenger(settings, run=Ran())
    conv = Conversation()
    run(brain.handle("call dad", conv))
    r = run(brain.handle("yes", conv))
    assert "phone line isn't set up" in r.text and r.actions == []


def test_twilio_is_told_to_ring_and_connect_the_sound_to_this_call_only(settings):
    hub, s, ws, spoken, fake, sent = calling(settings)

    async def go():
        await hub.calls.start(s, "Nokia", "07900 900999")
        call = hub.calls.current
        hub.calls._tasks[-1].cancel()
        return call
    call = asyncio.run(go())
    method, path, data = fake.asked[0]
    assert (method, path) == ("POST", "Calls.json") and data["To"] == "+447900900999"
    assert data["From"] == "+447000000001"
    assert f'<Stream url="wss://pretend.trycloudflare.com/call/{call.key}"/>' in data["Twiml"]
    assert len(call.key) >= 30 and call.sid == "SM1"


def test_busy_no_answer_and_phone_off_are_said(settings):
    for status, said in (("busy", "Nokia's line is busy."), ("no-answer", "Nokia didn't answer."),
                         ("failed", "The call to Nokia didn't connect. Their phone may be switched off or out of signal.")):
        hub, s, ws, spoken, fake, sent = calling(settings, status)

        async def go():
            await hub.calls.start(s, "Nokia", "07900900999")
            await asyncio.gather(*hub.calls._tasks)
        asyncio.run(go())
        assert spoken == [said] and hub.calls.current is None


def test_a_trial_line_refusing_to_call_is_explained(settings):
    hub, s, ws, spoken, fake, sent = calling(settings)
    fake.refuse = {"code": 21219, "http_error": 400}
    asyncio.run(hub.calls.start(s, "Dad", "07700900123"))
    assert "free trial" in spoken[0] and hub.calls.current is None


def test_when_they_answer_the_sound_runs_both_ways_and_ends_with_call_ended(settings):
    hub, s, ws, spoken, fake, sent = calling(settings, "in-progress")
    hello = base64.b64encode(to_phone(np.full(320, 5000, np.int16))).decode()

    async def go():
        await hub.calls.start(s, "Nokia", "07900900999")
        call = hub.calls.current
        phone = FakePhone(call.key, [{"event": "connected"},
                                     {"event": "start", "start": {"callSid": "SM1", "streamSid": "MZ1"}},
                                     {"event": "media", "media": {"payload": hello}},
                                     {"event": "media", "media": {"payload": hello}}])
        stream = asyncio.create_task(hub.calls._stream(phone))
        await asyncio.sleep(0.02)
        assert s.call is call and call.connected and s.state == "speaking"
        s.feed(np.full(320, 3000, np.int16).tobytes())  # you talking into the desk unit
        await stream
        await asyncio.sleep(0.02)
        fake.status = {"status": "completed"}  # they hung up
        await asyncio.gather(*[t for t in hub.calls._tasks if not t.done()], return_exceptions=True)
        return phone
    phone = asyncio.run(go())
    assert "audio_start" in ws.types() and ws.types()[-2:] == ["stop_audio", "state"]
    assert len(sent) == 2 and len(sent[0]) == 1 + 640  # their voice reached the speaker, at Buddy's sample rate
    assert phone.sent and phone.sent[0]["streamSid"] == "MZ1"  # your voice went to the phone
    assert len(base64.b64decode(phone.sent[0]["media"]["payload"])) == 160
    assert spoken == ["Call ended."] and s.call is None and hub.calls.current is None and s.state == "idle"


def test_a_stranger_connecting_to_the_call_listener_is_turned_away(settings):
    hub, s, ws, spoken, fake, sent = calling(settings)

    async def go():
        nobody = FakePhone("guess", [{"event": "start", "start": {"callSid": "SM1", "streamSid": "X"}}])
        await hub.calls._stream(nobody)  # no call at all
        await hub.calls.start(s, "Nokia", "07900900999")
        hub.calls._tasks[-1].cancel()
        await hub.calls._stream(nobody)  # a call, but the wrong key
        return nobody
    nobody = asyncio.run(go())
    assert nobody.closed and s.call is None and "audio_start" not in ws.types()


def test_the_button_hangs_up(settings):
    hub, s, ws, spoken, fake, sent = calling(settings)

    async def go():
        await hub.calls.start(s, "Nokia", "07900900999")
        hub.calls._tasks[-1].cancel()
        await s.on_message({"type": "button"})
    asyncio.run(go())
    assert fake.asked[-1] == ("POST", "Calls/SM1.json", {"Status": "completed"})
    assert "listening" not in [m.get("state") for m in ws.sent]  # the button didn't start listening instead


def test_nothing_on_the_mac_is_used_for_calls():
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1] / "buddy"
    code = (src / "messaging.py").read_text() + (src / "brain.py").read_text()
    for gone in ("tel:", "FaceTime\"", "PRESS_CALL", "on the Mac now"):
        assert gone not in code, gone


def test_a_refusal_twilio_gives_no_number_for_still_says_why(settings):
    """Dec 2026: the trial refused the call with error 0 and Buddy only said "Twilio wouldn't take it"."""
    hub, s, ws, spoken, fake, sent = calling(settings)
    fake.refuse = {"code": 0, "http_error": 400, "message": "Invalid or disallowed parameters provided - trial "
                   "accounts have limited parameter access, upgrade your account to unlock full functionality"}
    asyncio.run(hub.calls.start(s, "Nokia", "07900900999"))
    assert "free trial" in spoken[0] and "Upgrading" in spoken[0]
    hub, s, ws, spoken, fake, sent = calling(settings)
    fake.refuse = {"code": 99999, "http_error": 400, "message": "Something odd."}
    asyncio.run(hub.calls.start(s, "Nokia", "07900900999"))
    assert spoken[0] == "I couldn't start the call: Twilio wouldn't take it (Something odd)."
