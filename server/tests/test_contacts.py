"""Emailing, texting and calling people (Dec 2026): a contacts list in Buddy's settings, family words understood
("my father" finds Dad), everything read back and sent only after a yes. Nothing is ever really sent in tests."""
import types

from fastapi.testclient import TestClient

from buddy.brain import Conversation
from buddy.contacts import ContactBook, find
from buddy.memory import MemoryManager, MemoryStore
from buddy.messaging import Messenger
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_llm_brain import make_brain, run


class Ran:
    """Stands in for subprocess.run: records what would have been run."""
    def __init__(self, code=0, err=""):
        self.calls, self.code, self.err = [], code, err

    def __call__(self, args, **kw):
        self.calls.append(args)
        return types.SimpleNamespace(returncode=self.code, stderr=self.err, stdout="pressed\n")


class FakeTwilio:
    """Stands in for Twilio's web API: records what was asked, answers from a script."""
    def __init__(self):
        self.asked, self.status, self.inbox, self.refuse = [], {"status": "queued"}, [], None

    async def __call__(self, method, path, data=None, params=None):
        self.asked.append((method, path, data or params))
        if method == "POST":
            return self.refuse or {"sid": "SM1", "status": "queued"}
        if path == "Messages.json":
            return {"messages": self.inbox}
        return self.status


def line_for(settings, fake):
    from buddy.twilio_line import TwilioLine
    settings.update({"twilio_account_sid": "ACtest", "twilio_number": "+447000000001"})
    settings.set_secret("TWILIO_AUTH_TOKEN", "test-token")
    return TwilioLine(settings, request=fake)


def family(tmp_path):
    book = ContactBook(tmp_path / "contacts.json")
    book.upsert({"name": "Dad", "relation": "my dad", "phone": "07700 900 123", "email": "dad@example.com"})
    book.upsert({"name": "Mum", "relation": "my mum", "email": "mum@example.com"})
    book.upsert({"name": "Emma", "relation": "my sister", "phone": "+44 7700 900456"})
    book.upsert({"name": "Family", "group": True, "members": ["Mum", "Dad", "Emma"]})
    return book


def brain_with(settings, apis, claude, tmp_path, ran=None):
    brain = make_brain(settings, apis, claude)
    brain.contacts = family(tmp_path)
    brain.twilio = FakeTwilio()  # texts go to this pretend phone line: nothing is really sent
    brain.messenger = Messenger(settings, run=ran or Ran(), line=line_for(settings, brain.twilio))
    return brain


def test_family_words_find_the_right_person(tmp_path):
    book = family(tmp_path)
    assert [c.name for c in book.match("my father")] == ["Dad"]
    assert [c.name for c in book.match("dad")] == ["Dad"]
    assert [c.name for c in book.match("mom")] == ["Mum"]
    assert [c.name for c in book.match("my sis")] == ["Emma"]
    assert [c.name for c in book.match("emma")] == ["Emma"]
    assert [c.name for c in book.match("the family group chat")] == ["Family"]
    assert book.get(1).phone == "07700900123"  # tidied
    again = ContactBook(tmp_path / "contacts.json")  # kept on disk
    assert len(again.list()) == 4


def test_anything_else_asks_haiku_about_just_the_contacts(tmp_path, settings, claude):
    from buddy.claude import ClaudeLLM
    book = family(tmp_path)
    claude.script = [claude_message(claude_text('{"id": 1}'))]
    c = run(find(book, "Richard", ClaudeLLM(settings, claude.client()), "Dad is called Richard."))
    assert c.name == "Dad"
    req = claude.requests[0]
    assert req["model"] == "claude-haiku-5-5" and "Dad is called Richard" in str(req["messages"])


def test_text_dad_is_read_back_and_sent_only_after_yes(settings, apis, claude, tmp_path):
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    conv = Conversation()
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "text", "who": "my father",
                                                                    "message": "I'm on my way home"}))]
    r = run(brain.handle("text my father I'm on my way home", conv))
    assert r.text == 'Here\'s the message to Dad: "I\'m on my way home". Send it?'
    assert ran.calls == [] and claude.requests == []  # nothing sent yet, and Claude wasn't even needed
    r = run(brain.handle("yes", conv))
    assert r.text == "Sent to Dad."
    assert brain.twilio.asked[0][2]["To"] == "+447700900123" and brain.twilio.asked[0][2]["Body"] == "I'm on my way home"
    assert ran.calls == []  # the Mac's Messages app is never touched


def test_no_or_a_change_means_nothing_is_sent(settings, apis, claude, tmp_path):
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    conv = Conversation()
    ask = claude_message(claude_tool("contact_someone", {"how": "text", "who": "emma", "message": "see you soon"}))
    claude.script = [ask]
    run(brain.handle("text Emma see you soon", conv))
    assert run(brain.handle("no, don't", conv)).text == "Okay, I haven't sent it."
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "text", "who": "emma",
                                                                    "message": "see you soon, love you"}))]
    run(brain.handle("text Emma see you soon", conv))
    r = run(brain.handle("yes but add love you at the end", conv))
    assert "love you" in r.text and r.text.endswith("Send it?")
    assert ran.calls == [] and brain.twilio.asked == []


def test_calling_starts_facetime_after_a_yes(settings, apis, claude, tmp_path):
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    conv = Conversation()
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "call", "who": "dad"}))]
    assert run(brain.handle("call dad", conv)).text == "Call Dad now?"
    assert run(brain.handle("yes", conv)).text == "Calling Dad on the Mac now."
    assert ran.calls[0] == ["open", "tel:07700900123"]
    assert ran.calls[1][0] == "osascript" and 'whose name is "Call"' in ran.calls[1][2]  # presses Call, so it rings


def test_call_nokia_needs_no_claude_and_says_if_it_could_not_press_call(settings, apis, claude, tmp_path):
    """Dec 2026: "can you call Nokia?" got "Calling Nokia now." and nothing happened: Claude never used the tool."""
    class Stuck(Ran):
        def __call__(self, args, **kw):
            self.calls.append(args)
            return types.SimpleNamespace(returncode=0, stderr="", stdout="not pressed\n")
    ran = Stuck()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    brain.contacts.upsert({"name": "Nokia", "relation": "my nokia phone for testing", "phone": "07900 900999",
                           "sms": True})
    conv = Conversation()
    assert run(brain.handle("Thank you. Now, um can you call Nokia?", conv)).text == "Call Nokia now?"
    assert claude.requests == []
    r = run(brain.handle("Yes.", conv))
    assert "Press Call on the Mac" in r.text and ran.calls[0] == ["open", "tel:07900900999"]


def test_saying_it_called_without_calling_is_caught(settings, apis, claude, tmp_path):
    brain = brain_with(settings, apis, claude, tmp_path)
    claude.script = [claude_message(claude_text("I've sent the message to Dad.")),
                     claude_message(claude_tool("contact_someone", {"how": "text", "who": "dad", "message": "hi"}))]
    r = run(brain.handle("let dad know I said hi", Conversation()))
    assert r.text.endswith("Send it?")
    assert "nothing was called or sent" in str(claude.requests[1]["system"])


def test_the_prompt_lists_who_without_numbers(settings, apis, claude, tmp_path):
    brain = brain_with(settings, apis, claude, tmp_path)
    static, dynamic = run(brain.system_parts())
    assert "Dad (my dad): email, mobile" in dynamic and "Family: group chat" in dynamic
    assert "07700" not in dynamic and "@" not in dynamic


def test_memories_are_sorted_by_haiku_and_contact_details_moved(settings, claude, tmp_path):
    from buddy.claude import ClaudeLLM
    store = MemoryStore(tmp_path / "memory.json")
    a, _ = store.add("Dad's email is dad@example.com")
    b, _ = store.add("Likes pizza")
    mgr = MemoryManager(store, ClaudeLLM(settings, claude.client()), settings)
    mgr.contacts = ContactBook(tmp_path / "contacts.json")
    claude.script = [claude_message(claude_text(
        '{"categories":[{"id":%d,"category":"people"},{"id":%d,"category":"preferences"}],'
        '"contacts":[{"name":"Dad","relation":"my dad","email":"dad@example.com"}]}' % (a.id, b.id)))]
    r = run(mgr.sort())
    assert store.get(a.id).category == "people" and store.get(b.id).category == "preferences"
    assert mgr.contacts.list()[0].email == "dad@example.com"
    assert claude.requests[0]["model"] == "claude-haiku-5-5"


def test_contacts_page_api(settings, apis):
    from buddy.main import create_app
    app = create_app(settings, apis.client(), None, apis.stt())
    with TestClient(app) as client:
        r = client.post("/api/contacts", json={"name": "Dad", "relation": "my dad", "phone": "07700 900123"})
        assert r.json()["contacts"][0]["phone"] == "07700900123"
        assert client.post("/api/contacts", json={"name": "X", "email": "nope"}).status_code == 400
        cid = r.json()["contacts"][0]["id"]
        assert client.delete(f"/api/contacts/{cid}").json()["contacts"] == []
        r = client.post("/api/secrets", json={"name": "GMAIL_APP_PASSWORD", "value": "abcd"})
        assert r.json()["keys"]["GMAIL_APP_PASSWORD"]["set"]


# ---------- sounds, texts coming in, and texts that didn't go (Dec 2026) ----------
def test_sent_and_calling_play_their_sounds(settings, apis, claude, tmp_path):
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    conv = Conversation()
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "text", "who": "dad", "message": "hi"}))]
    run(brain.handle("text dad hi", conv))
    r = run(brain.handle("yes", conv))
    assert r.actions == [{"type": "sound", "name": "message_sent"},
                         {"type": "sent_text", "name": "Dad", "phone": "07700900123", "sid": "SM1"}]
    run(brain.handle("call dad", conv))
    assert run(brain.handle("yes", conv)).actions == [{"type": "sound", "name": "calling"}]


def test_your_own_sounds_come_from_the_data_folder_and_fit_the_speaker(settings):
    from buddy.hub import BYTES_PER_S, user_sound
    d = settings.data_dir / "sounds"
    d.mkdir(parents=True, exist_ok=True)
    (d / "message_sent.pcm").write_bytes(b"\x01\x00" * 16000 * 4)  # 4 seconds: too long for the desk unit
    assert len(user_sound(settings.data_dir, "message_sent")) == int(1.5 * BYTES_PER_S)
    assert user_sound(settings.data_dir, "no_such_sound") == b""


def test_text_nokia_hello_needs_no_claude_and_asks_only_once(settings, apis, claude, tmp_path):
    """Dec 2026: "I'll text Nokia Hello for you. Shall I send it?" / yes / "Here's the message... Send it?" / yes.
    One read-back is enough."""
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    brain.contacts.upsert({"name": "Nokia", "relation": "my nokia phone for testing", "phone": "07900900999"})
    conv = Conversation()
    r = run(brain.handle("Hey buddy, can you text Nokia saying hello there", conv))
    assert r.text == 'Here\'s the message to Nokia: "Hello there". Send it?' and claude.requests == []
    assert run(brain.handle("Yes.", conv)).text == "Sent to Nokia."
    assert brain.twilio.asked[0][2] == {"To": "+447900900999", "From": "+447000000001", "Body": "Hello there"}
    conv = Conversation()
    r = run(brain.handle("message my dad I'm on my way home", conv))
    assert r.text == 'Here\'s the message to Dad: "I\'m on my way home". Send it?'


# ---------- Buddy's own phone line (Twilio), Dec 2026 ----------
def test_with_a_phone_line_texts_go_through_it_and_not_messages(settings, apis, claude, tmp_path):
    ran, fake = Ran(), FakeTwilio()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    brain.messenger = Messenger(settings, run=ran, line=line_for(settings, fake))
    conv = Conversation()
    run(brain.handle("text dad I'm on my way", conv))
    r = run(brain.handle("yes", conv))
    assert r.text == "Sent to Dad." and ran.calls == []  # the Mac's Messages wasn't touched
    assert fake.asked == [("POST", "Messages.json", {"To": "+447700900123", "From": "+447000000001",
                                                     "Body": "I'm on my way"})]
    assert {"type": "sent_text", "name": "Dad", "phone": "07700900123", "sid": "SM1"} in r.actions


def test_the_phone_line_says_why_a_text_failed(settings):
    fake = FakeTwilio()
    line = line_for(settings, fake)
    assert run(line.result("SM1")) == (None, "")  # still on its way
    fake.status = {"status": "undelivered", "error_code": 30003}
    assert run(line.result("SM1")) == (False, "their phone is switched off or has no signal")
    fake.status = {"status": "delivered"}
    assert run(line.result("SM1")) == (True, "")


def test_a_trial_line_refusing_an_unverified_number_is_explained(settings, apis, claude, tmp_path):
    fake = FakeTwilio()
    fake.refuse = {"code": 21608, "message": "unverified", "http_error": 400}
    brain = brain_with(settings, apis, claude, tmp_path)
    brain.messenger = Messenger(settings, run=Ran(), line=line_for(settings, fake))
    conv = Conversation()
    run(brain.handle("text dad hi there", conv))
    r = run(brain.handle("yes", conv))
    assert "free trial" in r.text and "verified" in r.text and r.actions == []


def test_texts_to_buddys_number_are_picked_up_once(settings):
    fake = FakeTwilio()
    line = line_for(settings, fake)
    fake.inbox = [{"sid": "SM0", "direction": "inbound", "from": "+447700900123", "body": "old"}]
    assert run(line.incoming()) == []  # what was already there isn't news
    fake.inbox = [{"sid": "SM9", "direction": "inbound", "from": "+447700900123", "body": "home at 6"},
                  {"sid": "SM8", "direction": "outbound-api", "from": "+447000000001", "body": "mine"}] + fake.inbox
    assert run(line.incoming()) == [{"from": "+447700900123", "text": "home at 6"}]
    assert run(line.incoming()) == []


def test_the_hub_says_when_a_text_did_not_get_through(settings):
    import asyncio
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    fake = FakeTwilio()
    fake.status = {"status": "failed", "error_code": 30005}
    hub.line = line_for(settings, fake)
    hub.SENT_CHECKS = (0,)
    asyncio.run(hub._check_sent(s, "Nokia", "07900900999", 0, "SM1"))
    assert spoken == ["That message to Nokia didn't get through: that number doesn't exist any more."]


def test_numbers_are_written_the_international_way():
    from buddy.twilio_line import e164
    assert e164("07700 900123") == "+447700900123" and e164("+44 7700 900123") == "+447700900123"
    assert e164("0044 7700 900123") == "+447700900123"


# ---------- Twilio only: the Mac's Messages app is gone (Dec 2026) ----------
def test_without_a_phone_line_nothing_is_sent_and_buddy_says_to_set_it_up(settings, apis, claude, tmp_path):
    """Dec 2026: with no Twilio details Buddy fell back to Messages on the Mac and asked for a Mac permission."""
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    brain.messenger = Messenger(settings, run=ran)  # no phone line
    conv = Conversation()
    run(brain.handle("text dad hi there", conv))
    r = run(brain.handle("yes", conv))
    assert "phone line isn't set up" in r.text and r.actions == [] and ran.calls == []


def test_a_group_chat_cannot_be_texted_and_nothing_goes(settings, apis, claude, tmp_path):
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    conv = Conversation()
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "text", "who": "the family group",
                                                                    "message": "dinner's ready"})),
                     claude_message(claude_text("I can't text a group. Shall I text one of them?"))]
    r = run(brain.handle("message the family group dinner's ready", conv))
    assert "group" in r.text and conv.pending is None
    assert "one person at a time" in str(claude.requests[1]["messages"])
    assert ran.calls == [] and brain.twilio.asked == []


def test_a_text_to_buddys_number_is_matched_to_a_contact(settings):
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    hub.contacts.upsert({"name": "Nokia", "phone": "07900 900999"})
    assert hub._who("+447900900999").name == "Nokia" and hub._who("+447111111111") is None and hub._who("") is None


def test_no_messages_app_code_is_left():
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1] / "buddy"
    assert not (src / "inbox.py").exists()
    code = (src / "messaging.py").read_text() + (src / "hub.py").read_text()
    for gone in ("sms:", 'application "Messages"', 'process "Messages"', "chat.db", "sync_people"):
        assert gone not in code, gone



def test_the_phone_line_has_its_own_tab_with_a_labelled_box_for_each_thing():
    """Dec 2026: the Auth Token box was an unlabelled box at the bottom of Contacts and couldn't be found."""
    import pathlib
    web = pathlib.Path(__file__).resolve().parents[1] / "web"
    page = (web / "index.html").read_text()
    panel = page[page.index('id="panel-phone"'):page.index('id="panel-memory"')]
    assert 'data-tab="phone"' in page and page.count('id="twilio-token"') == 1
    for label in ("1. Account SID", "2. Auth Token", "3. Buddy's number"):
        assert f"<label>{label}" in panel
    assert "Still needed" in (web / "app.js").read_text()
