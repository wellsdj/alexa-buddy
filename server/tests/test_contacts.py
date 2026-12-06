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
    assert ran.calls == [] and len(claude.requests) == 1  # nothing sent yet, and no second round trip
    r = run(brain.handle("yes", conv))
    assert r.text == "Sent to Dad."
    [args] = ran.calls
    assert args[0] == "osascript" and args[-3:] == ["I'm on my way home", "07700900123", "imessage"]  # passed, never pasted in


def test_no_or_a_change_means_nothing_is_sent(settings, apis, claude, tmp_path):
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    conv = Conversation()
    ask = claude_message(claude_tool("contact_someone", {"how": "text", "who": "emma", "message": "see you soon"}))
    claude.script = [ask]
    run(brain.handle("text Emma see you soon", conv))
    assert run(brain.handle("no, don't", conv)).text == "Okay, I haven't sent it."
    claude.script = [ask, claude_message(claude_tool("contact_someone", {"how": "text", "who": "emma",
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


def test_a_phone_that_is_not_an_iphone_gets_a_normal_text(settings, apis, claude, tmp_path):
    """Dec 2026: a text to a Nokia went as an iMessage, which Messages took and never delivered."""
    ran = Ran()
    brain = brain_with(settings, apis, claude, tmp_path, ran)
    brain.contacts.upsert({"name": "Nokia", "phone": "07900900999", "sms": True})
    conv = Conversation()
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "text", "who": "nokia", "message": "hi"}))]
    run(brain.handle("text nokia hi", conv))
    run(brain.handle("yes", conv))
    assert ran.calls[0][-3:] == ["hi", "07900900999", "sms"]


def test_email_needs_setting_up_first_and_says_how(settings, apis, claude, tmp_path):
    brain = brain_with(settings, apis, claude, tmp_path)
    claude.script = [claude_message(claude_tool("contact_someone", {"how": "email", "who": "mum", "message": "hi"})),
                     claude_message(claude_text("I need your Gmail address first."))]
    run(brain.handle("email mum hi", Conversation()))
    result = claude.requests[1]["messages"][-1]["content"][0]["content"]
    assert "email isn't set up" in result and "Gmail" in result


def test_email_sends_from_gmail_after_yes(settings, apis, claude, tmp_path):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=0):
            sent.append((host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, user, pw):
            sent.append(("login", user, pw))

        def send_message(self, msg):
            sent.append(("to", msg["To"], msg["Subject"], msg.get_content().strip()))
    settings.update({"email_address": "me@gmail.com"})
    settings.set_secret("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
    brain = brain_with(settings, apis, claude, tmp_path)
    brain.messenger = Messenger(settings, run=Ran(), smtp=FakeSMTP)
    conv = Conversation()
    claude.script = [claude_message(claude_tool("contact_someone", {
        "how": "email", "who": "mum", "message": "Can you pick me up at 5?", "subject": "Pick up"}))]
    assert "Shall I send it?" in run(brain.handle("email mum can you pick me up at 5", conv)).text
    assert run(brain.handle("yes please", conv)).text == "Sent the email to Mum."
    assert ("login", "me@gmail.com", "abcdefghijklmnop") in sent
    assert ("to", "mum@example.com", "Pick up", "Can you pick me up at 5?") in sent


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


def test_the_messages_scripts_avoid_words_messages_reserves():
    """Dec 2026: "Messages wouldn't send that": the script had a variable called kind, a word Messages owns, so it
    stopped with "Can't set kind" before sending anything."""
    import re
    from buddy.messaging import GROUP_SCRIPT, TEXT_SCRIPT
    for script in (TEXT_SCRIPT, GROUP_SCRIPT):
        names = set(re.findall(r"^\s*set (\w+) to", script, re.M))
        assert names <= {"theText", "theTarget", "sendAs", "theService"}, names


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
