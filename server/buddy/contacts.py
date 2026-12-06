"""Contacts: the people (and group chats) Buddy can email, text or call for you.

Kept in data/contacts.json and edited on the settings page (Contacts tab), or filled in from memory ("Dad's email
is ..."). Each has a name, how you know them ("my dad"), and a phone number and/or email. Texts go through Buddy's own phone line, one
person at a time (group chats can't be texted).

Finding someone: "dad", "my father", "papa" all find the contact you saved as Dad. Family words are matched by
rules (instant, free); anything else falls back to a quick Haiku guess over just the contacts list (Dec 2026).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

log = logging.getLogger("buddy.contacts")

# Words that mean the same person. Each set is one relation.
FAMILY = [
    {"dad", "father", "papa", "pa", "daddy", "pops", "pop"},
    {"mum", "mom", "mother", "mummy", "mommy", "mam", "ma", "mama", "mamma"},
    {"sister", "sis"},
    {"brother", "bro"},
    {"grandma", "gran", "granny", "nan", "nana", "nanna", "grandmother", "grandmum", "grandmom", "nanny"},
    {"grandad", "grandpa", "granddad", "grandfather", "gramps", "grampa"},
    {"aunt", "auntie", "aunty"},
    {"uncle"},
    {"cousin"},
    {"stepdad", "stepfather"},
    {"stepmum", "stepmom", "stepmother"},
]
FILLER = re.compile(r"\b(my|the|our|to|a|an|please|group|chat)\b", re.I)


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def _family(word: str) -> int | None:
    for i, group in enumerate(FAMILY):
        if word in group:
            return i
    return None


def clean_phone(phone: str) -> str:
    """Keep the + and the digits: "07700 900 123" -> "07700900123"."""
    p = (phone or "").strip()
    return ("+" if p.startswith("+") else "") + re.sub(r"\D", "", p)


EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass
class Contact:
    id: int
    name: str                 # "Dad", "Emma", "Family"
    relation: str = ""        # how you know them: "my dad", "my sister", "friend from tennis"
    phone: str = ""
    email: str = ""
    sms: bool = False         # not an iPhone: texts go as normal SMS (through your iPhone), not iMessage
    group: bool = False       # a group chat (kept from before; Buddy's phone line can't text groups)
    chat: str = ""            # the group chat's name, if different from `name`
    members: list[str] = field(default_factory=list)  # who's in the group (names), for context
    updated: float = field(default_factory=time.time)

    def has(self) -> list[str]:
        if self.group:
            return ["group chat"]
        return [w for w, v in (("email", self.email), ("mobile", self.phone)) if v]

    def label(self) -> str:
        bits = self.name + (f" ({self.relation})" if self.relation and self.relation.lower() != self.name.lower() else "")
        return bits


class ContactBook:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.items: list[Contact] = []
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text())
            fields = Contact.__dataclass_fields__
            self.items = [Contact(**{k: v for k, v in c.items() if k in fields}) for c in raw.get("contacts", [])]
        except FileNotFoundError:
            self.items = []
        except Exception as e:  # noqa: BLE001 - a broken file mustn't stop Buddy
            log.warning("couldn't read contacts: %s", e)
            self.items = []

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"contacts": [asdict(c) for c in self.items]}, indent=1))
        tmp.replace(self.path)

    def list(self) -> list[Contact]:
        return list(self.items)

    def get(self, cid: int) -> Contact | None:
        return next((c for c in self.items if c.id == cid), None)

    def upsert(self, data: dict, merge_only: bool = False) -> Contact:
        """Add or change a contact. With an id, that one; else one with the same name. merge_only: fill in blanks
        but never overwrite what's there (for details found in memory)."""
        email = str(data.get("email") or "").strip()
        if email and not EMAIL.match(email):
            raise ValueError(f"that doesn't look like an email address: {email}")
        with self._lock:
            c = self.get(int(data["id"])) if str(data.get("id", "")).isdigit() else None
            name = str(data.get("name", "")).strip()
            if c is None and name:
                c = next((x for x in self.items if x.name.lower() == name.lower()), None)
            if c is None:
                if not name:
                    raise ValueError("a contact needs a name")
                c = Contact(id=max([x.id for x in self.items] + [0]) + 1, name=name)
                self.items.append(c)
            for k in ("name", "relation", "phone", "email", "chat"):
                if k in data and data[k] is not None:
                    v = str(data[k]).strip()
                    if k == "phone":
                        v = clean_phone(v)
                    if v and (not merge_only or not getattr(c, k)):
                        setattr(c, k, v)
                    elif not v and not merge_only and k != "name":
                        setattr(c, k, "")
            if "group" in data and not merge_only:
                c.group = bool(data["group"])
            if "sms" in data and not merge_only:
                c.sms = bool(data["sms"])
            if isinstance(data.get("members"), list) and not merge_only:
                c.members = [str(m).strip() for m in data["members"] if str(m).strip()]
            c.updated = time.time()
            self.save()
            return c

    def delete(self, cid: int) -> bool:
        with self._lock:
            before = len(self.items)
            self.items = [c for c in self.items if c.id != cid]
            if len(self.items) != before:
                self.save()
                return True
            return False

    # ---------- finding someone ----------
    def match(self, who: str, strict: bool = False) -> list[Contact]:
        """Contacts that "who" plainly means, by rules: name, how you know them, or a family word for it.
        strict: every word said must belong to the contact ("my dad", not "my dad I'm on")."""
        said = [w for w in _words(FILLER.sub(" ", who or ""))]
        if not said:
            return []
        named = [c for c in self.items if c.name.lower() == " ".join(said)]
        if named:
            return named  # said exactly as saved ("Mummy"): that one, not also "Mum" by the family rule
        out = []
        for c in self.items:
            mine = _words(c.name) + _words(c.relation)
            if strict and not all(w in mine or (_family(w) is not None and _family(w) in {_family(x) for x in mine})
                                  for w in said):
                continue
            if " ".join(said) in (c.name.lower(), c.relation.lower(), re.sub(r"^my ", "", c.relation.lower())):
                out.append(c)
                continue
            fam_said = {_family(w) for w in said} - {None}
            fam_mine = {_family(w) for w in mine} - {None}
            if fam_said and fam_said & fam_mine:
                out.append(c)
            elif set(said) <= set(mine) and not fam_said:
                out.append(c)
        return out

    def summary(self) -> str:
        """One line for Buddy's prompt: who's there and what Buddy has for them (never the numbers themselves)."""
        if not self.items:
            return ""
        return "; ".join(f"{c.label()}: {', '.join(c.has()) or 'no number or email yet'}" for c in self.items)


FIND_PROMPT = """Which saved contact does the user mean? They said: "{who}".
Contacts:
{listing}
{memories}Pick by meaning, not spelling: "my father" is the contact saved as Dad; "Nana" may be "Grandma"; a first
name may be in the memories ("Dad is called Richard"). Reply with JSON only: {{"id": <the contact's id>}}, or
{{"id": null}} if none of them fits."""


async def find(book: ContactBook, who: str, llm=None, memories: str = "") -> Contact | None:
    """The contact "who" means: by rules first, then a quick Haiku guess over just the contacts (cheap)."""
    hits = book.match(who)
    if len(hits) == 1:
        return hits[0]
    pool = hits or book.list()
    if not pool or llm is None:
        return None
    listing = "\n".join(f"id {c.id}: {c.label()}" + (f" (group: {', '.join(c.members)})" if c.members else "")
                        for c in pool)
    mem = f"What Buddy knows about the people in their life:\n{memories}\n" if memories else ""
    try:
        from .llm import parse_json_loose
        res = await llm.chat([{"role": "user", "content": FIND_PROMPT.format(who=who, listing=listing, memories=mem)}],
                             tier="fast", json_mode=True, max_tokens=30)
        data = parse_json_loose(res.content or "") or {}
        cid = data.get("id")
        return book.get(int(cid)) if str(cid).isdigit() else None
    except Exception as e:  # noqa: BLE001
        log.info("contact guess failed: %s", e)
        return None
