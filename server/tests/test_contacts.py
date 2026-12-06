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
    brain.messenger = Messenger(settings, run=ran or Ran())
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
    assert ran.calls[0] == ["open", "sms:07700900123&body=I%27m%20on%20my%20way%20home"]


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
    assert ran.calls == []


def test_a_group_text_goes_to_the_group_chat(settings, apis, claude, tmp_path):
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    conv = Conversation()
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "text", "who": "the family group",
                                                                    "message": "dinner's ready"}))]
    run(brain.handle("message the family group dinner's ready", conv))
    assert run(brain.handle("send it", conv)).text == "Sent to Family."
    assert "1st chat whose name" in ran.calls[0][2] and ran.calls[0][-1] == "Family"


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


def test_a_text_opens_an_ordinary_message_and_presses_return(settings, apis, claude, tmp_path):
    """Dec 2026: scripting Messages sent a Nokia an iMessage it could never get, then hung on a newer macOS. Now
    a new message is opened the normal way (Messages picks blue or green itself) and Return is pressed."""
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    brain.contacts.upsert({"name": "Nokia", "phone": "07900900999"})
    conv = Conversation()
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "text", "who": "nokia",
                                                                    "message": "Hello? It's me & you"}))]
    run(brain.handle("let nokia know hello it's me and you", conv))
    assert run(brain.handle("yes", conv)).text == "Sent to Nokia."
    assert ran.calls[0] == ["open", "sms:07900900999&body=Hello%3F%20It%27s%20me%20%26%20you"]
    assert ran.calls[1][0] == "osascript" and 'frontmost of process "Messages"' in ran.calls[1][2]
    assert 'tell application "Messages"' not in ran.calls[1][2]  # Messages itself is never scripted for this


def test_if_return_cannot_be_pressed_buddy_says_the_message_is_waiting(settings, apis, claude, tmp_path):
    class Stuck(Ran):
        def __call__(self, args, **kw):
            self.calls.append(args)
            return types.SimpleNamespace(returncode=0, stderr="", stdout="not pressed\n")
    brain = brain_with(settings, apis, claude, tmp_path, Stuck())
    conv = Conversation()
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "text", "who": "dad", "message": "hi"}))]
    run(brain.handle("text dad hi", conv))
    r = run(brain.handle("yes", conv))
    assert "Press Return there" in r.text and r.actions == []  # no "sent" sound: it hasn't gone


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
def fake_messages_db(path):
    import sqlite3
    db = sqlite3.connect(path)
    db.execute("create table handle (ROWID integer primary key, id text)")
    db.execute("create table message (ROWID integer primary key, text text, handle_id integer, is_from_me integer,"
               " date integer, error integer default 0, is_sent integer default 0, is_delivered integer default 0)")
    db.execute("insert into handle values (1, '+447700900123')")  # Dad, written the way Messages keeps numbers
    db.execute("insert into handle values (2, '+447999999999')")  # a stranger
    db.commit()
    return db


def test_a_text_from_a_contact_is_noticed_but_not_old_ones_or_strangers(tmp_path):
    from buddy.inbox import Inbox
    db = fake_messages_db(tmp_path / "chat.db")
    db.execute("insert into message (text, handle_id, is_from_me, date) values ('old one', 1, 0, 1)")
    db.commit()
    inbox = Inbox(family(tmp_path), tmp_path / "chat.db")
    assert inbox.new_messages() == [] and inbox.ok  # what was already there isn't announced
    db.execute("insert into message (text, handle_id, is_from_me, date) values ('home at 6', 1, 0, 2)")
    db.execute("insert into message (text, handle_id, is_from_me, date) values ('you won a prize', 2, 0, 3)")
    db.commit()
    [m] = inbox.new_messages()
    assert m["contact"].name == "Dad" and m["text"] == "home at 6"
    assert inbox.new_messages() == []  # only once


def test_a_text_that_failed_is_spotted(tmp_path):
    import time
    from buddy.inbox import APPLE_EPOCH, Inbox
    db = fake_messages_db(tmp_path / "chat.db")
    inbox = Inbox(family(tmp_path), tmp_path / "chat.db")
    now = time.time()
    stamp = int((now - APPLE_EPOCH) * 1e9)
    assert inbox.sent_ok("07700900123", now) is None  # nothing recorded yet: can't tell
    db.execute("insert into message (text, handle_id, is_from_me, date, error) values ('hi', 1, 1, ?, 22)", (stamp,))
    db.commit()
    assert inbox.sent_ok("07700 900 123", now) is False
    db.execute("update message set error = 0, is_sent = 1")
    db.commit()
    assert inbox.sent_ok("07700900123", now) is True


def test_no_access_to_messages_just_means_buddy_cannot_tell(tmp_path):
    from buddy.inbox import Inbox
    inbox = Inbox(family(tmp_path), tmp_path / "nothing-here" / "chat.db")
    assert inbox.new_messages() == [] and inbox.sent_ok("07700900123", 0) is None and not inbox.ok


def test_sent_and_calling_play_their_sounds(settings, apis, claude, tmp_path):
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    conv = Conversation()
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "text", "who": "dad", "message": "hi"}))]
    run(brain.handle("text dad hi", conv))
    r = run(brain.handle("yes", conv))
    assert r.actions == [{"type": "sound", "name": "message_sent"},
                         {"type": "sent_text", "name": "Dad", "phone": "07700900123"}]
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
    assert ran.calls[0][1].startswith("sms:07900900999&body=Hello%20there")
    conv = Conversation()
    r = run(brain.handle("message my dad I'm on my way home", conv))
    assert r.text == 'Here\'s the message to Dad: "I\'m on my way home". Send it?'


def test_people_from_the_messages_sidebar_become_contacts(tmp_path):
    """Dec 2026: "contact anyone on the left side bar": with Full Disk Access, the people you've been texting
    (named from the Mac's Contacts) are added by themselves; what you typed in is never overwritten."""
    import sqlite3
    from buddy.inbox import Inbox
    db = fake_messages_db(tmp_path / "chat.db")
    db.execute("create table chat (ROWID integer primary key, chat_identifier text, display_name text, style integer)")
    db.execute("create table chat_handle_join (chat_id integer, handle_id integer)")
    db.execute("create table chat_message_join (chat_id integer, message_id integer, message_date integer)")
    db.execute("insert into handle values (3, '+447111222333')")
    db.execute("insert into chat values (1, '+447700900123', '', 45)")
    db.execute("insert into chat values (2, '+447111222333', '', 45)")
    db.execute("insert into chat values (3, '+447999999999', '', 45)")  # no name in Contacts: left out
    db.executemany("insert into chat_handle_join values (?, ?)", [(1, 1), (2, 3), (3, 2)])
    db.executemany("insert into chat_message_join values (?, ?, ?)", [(1, 1, 10), (2, 2, 30), (3, 3, 20)])
    db.commit()
    ab = tmp_path / "AddressBook" / "Sources" / "X"
    ab.mkdir(parents=True)
    a = sqlite3.connect(ab / "AddressBook-v22.abcddb")
    a.execute("create table ZABCDRECORD (Z_PK integer primary key, ZFIRSTNAME text, ZLASTNAME text, ZNICKNAME text,"
              " ZORGANIZATION text)")
    a.execute("create table ZABCDPHONENUMBER (ZOWNER integer, ZFULLNUMBER text)")
    a.execute("insert into ZABCDRECORD values (1, 'Mummy', NULL, NULL, NULL)")
    a.execute("insert into ZABCDRECORD values (2, 'Daddy', NULL, NULL, NULL)")
    a.execute("insert into ZABCDPHONENUMBER values (1, '07111 222333')")
    a.execute("insert into ZABCDPHONENUMBER values (2, '07700 900123')")
    a.commit()
    book = family(tmp_path)  # already has Dad on 07700900123, typed in by hand
    inbox = Inbox(book, tmp_path / "chat.db", tmp_path / "AddressBook")
    assert inbox.sync_people() == ["Mummy"]  # Daddy's number is already Dad's; the stranger has no name
    assert [c.name for c in book.match("mummy")] == ["Mummy"] and book.match("mummy")[0].phone == "+447111222333"
    assert inbox.sync_people() == []


# ---------- Buddy's own phone line (Twilio), Dec 2026 ----------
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
