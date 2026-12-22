"""Buddy itself: volume, voice, settings and the desk unit's Wi-Fi."""
from __future__ import annotations

import re

from .. import intents, loudness
from ..night import is_night
from .base import Reply


class DeviceSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "set_volume", "description": "Volume 0-10 for everything, music included, absolute or "
            "relative. Use it whenever they say something is too loud or too quiet: saying so without calling this "
            "changes nothing.", "parameters": {"type": "object", "properties": {
                "level": {"type": "integer"}, "change": {"type": "integer"}}}}},
        {"type": "function", "function": {
            "name": "switch_voice", "description": "Change the voice you speak with, among the user's saved voices. "
                                                   "step 1 = next, -1 = previous; or a 1-based number; or a voice name.",
            "parameters": {"type": "object", "properties": {
                "step": {"type": "integer"}, "number": {"type": "integer"}, "name": {"type": "string"}}}}},
        {"type": "function", "function": {
            "name": "get_settings", "description": "Look at your own settings and how you're doing: how fast your "
                                                   "answers are, the desk unit's connection, voice credits, who you "
                                                   "know by voice, and trouble hearing lately. Use it when asked "
                                                   "about yourself, or before changing a setting.",
            "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {
            "name": "change_setting", "description": "Change one of your own settings (get_settings lists them with "
                                                     "their ranges). Only when the user asks for it, or says yes after "
                                                     "you offered. Afterwards say in plain words what changed.",
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string"}, "value": {"type": "string"}}, "required": ["name", "value"]}}},
        {"type": "function", "function": {
            "name": "wifi", "description": "Change the Wi-Fi network the desk unit is on, only when the user asks. "
                                           "action 'scan' lists networks nearby; then read out a few names and ask which. "
                                           "action 'join' with the network's exact name from the scan (it asks for "
                                           "the password itself if one is needed).",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["scan", "join"]}, "ssid": {"type": "string"}},
                "required": ["action"]}}},
    ]

    def _set_volume(self, level: int, conv: Conversation) -> tuple[str, list[dict]]:
        """(what to say, what to do)."""
        level = loudness.clamp(level)
        self.volume = level
        s = self.settings
        s.update({"volume": level} if is_night(self.now().hour, int(s["night_from"]), int(s["night_until"]))
                 else {"volume": level, "night_saved_volume": -1})  # said by day: the morning's slow climb stops there
        return f"Volume {level}." if level else "", [{"type": "volume", "level": level}]

    def _switch_voice(self, a: dict) -> Reply:
        voices = [v for v in (self.settings["voices"] or []) if isinstance(v, dict) and (v.get("id") or "").strip()]
        if len(voices) < 2 and not a.get("name"):
            return Reply("You've only got one voice set up. Add more in Controls, under Voices.", intent="voice")
        current = next((i for i, v in enumerate(voices) if v["id"].strip() == self.settings["elevenlabs_voice_id"]), -1)
        if "number" in a:
            if not 1 <= a["number"] <= len(voices):
                return Reply(f"I've only got {len(voices)} voices.", intent="voice")
            i = a["number"] - 1
        elif "name" in a:
            want = a["name"].lower().strip()
            i = next((j for j, v in enumerate(voices) if (v.get("name") or "").lower().strip() == want), None)
            if i is None:
                i = next((j for j, v in enumerate(voices) if want in (v.get("name") or "").lower()), None)
            if i is None:
                return Reply(f"I haven't got a voice called {a['name']}.", intent="voice")
        else:
            i = (current + a.get("step", 1)) % len(voices)
        v = voices[i]
        self.settings.update({"elevenlabs_voice_id": v["id"].strip()})
        name = (v.get("name") or "").strip()
        return Reply(f"How's this? This is {name}." if name else f"How's this? This is voice {i + 1}.", intent="voice")

    async def _wifi_tool(self, a: dict, conv: Conversation) -> tuple[str, str, list]:
        if self.wifi is None or not self.wifi.devices():
            return "The desk unit isn't connected, so its Wi-Fi can't be changed right now.", "", []
        if a.get("action") == "scan" or not self.wifi.last_scan:
            nets = await self.wifi.wifi_scan()
            if nets is None:
                return "The desk unit didn't answer the Wi-Fi scan. Ask them to try again in a moment.", "", []
            if a.get("action") == "scan":
                current = self.wifi.wifi_current or "nothing"
                names = "; ".join(f"{n['ssid']} ({'no password' if n['open'] else 'password'})" for n in nets[:12])
                return (f"Currently on {current}. Networks nearby, strongest first: {names or 'none found'}. "
                        "Read out the first few names (not all) and ask which one."), "", []
        want = str(a.get("ssid", "")).strip()
        nets = self.wifi.last_scan or []
        match = next((n for n in nets if n["ssid"] == want), None) or next(
            (n for n in nets if n["ssid"].lower() == want.lower()), None) or next(
            (n for n in nets if want.lower() and want.lower() in n["ssid"].lower()), None)
        if not match:
            return (f"No network called '{want}' is in range. Networks nearby: "
                    + ", ".join(n["ssid"] for n in nets[:8]) + ". Ask which one they meant."), "", []
        ssid = match["ssid"]
        if match["open"]:
            await self.wifi.wifi_join(ssid, "")
            return "joining", self._joining_line(ssid), []
        conv.pending = {"intent": "wifi_pass", "ssid": ssid, "chars": [], "stage": "spell"}
        # wifi_join is an action tool: this line is said as it is, with no second trip to Claude.
        return "asking for the password", (f"{ssid} needs a password. Tell me it one character at a time. Say "
                                            "'capital' for capital letters, and 'done' when you've finished. "
                                            "What's the first one?"), []

    @staticmethod
    def _joining_line(ssid: str) -> str:
        return (f"Okay, joining {ssid} now. I'll go quiet for a moment. If your Mac is on {ssid} too, "
                "I'll be straight back; if not, I'll come back once I'm on a network your Mac is on.")

    async def _wifi_password(self, text: str, conv: Conversation, p: dict) -> Reply:
        """Spelling the Wi-Fi password, a character at a time. All on this computer: none of it goes to
        Claude or into the conversation history."""
        from ..spelling import correct, describe, parse_chars, read_back
        t = re.sub(r"[.!?]", "", intents.strip_wake(text).lower()).strip()
        chars, ssid = p["chars"], p["ssid"]

        def again(line: str) -> Reply:
            conv.pending = p
            return Reply(line, intent="wifi_pass", follow_up=True)

        if re.fullmatch(r"(cancel|never ?mind|stop|forget it|forget about it|leave it|quit)( it)?( please)?", t):
            return Reply("Okay, I'll stay on the Wi-Fi I'm on.", intent="wifi_pass")
        if re.fullmatch(r"(start (again|over)|restart|clear( it)?|from the (start|beginning))", t):
            p.update(chars=[], stage="spell")
            return again("Okay, from the start. What's the first character?")
        if p["stage"] == "spell":
            if re.fullmatch(r"(done|i'?m done|that'?s (it|all)|finished|i'?ve finished|end|that is it|that'?s everything)", t):
                if not chars:
                    return again("I haven't got any characters yet. What's the first one?")
                p["stage"] = "confirm"
                return again(f"Here's what I've got: {read_back(chars)}. That's {len(chars)} characters. "
                             "Is that right? Say yes to join, or tell me what to change, like 'number 3 should "
                             "be capital D'.")
            if re.fullmatch(r"(undo|delete( that| the last one)?|back|go back|remove( that| the last one)?|"
                            r"scratch that|oops|no that'?s wrong|wrong)", t):
                if chars:
                    gone = chars.pop()
                    return again(f"Took out {describe(gone)}. Next one?")
                return again("There's nothing to take out yet. What's the first character?")
            new = parse_chars(text)
            if not new:
                return again("Sorry, I didn't catch that. Say one character, like 'capital D', 'small d' or "
                             "'number 3', or say done.")
            chars.extend(new)
            return again(f"Yes, {read_back(new)}. Next?")
        # stage "confirm": read back, change bits, then join
        if re.fullmatch(r"(yes|yeah|yep|correct|that'?s (right|correct)|right|join( it)?|go( for it)?|yes please|"
                        r"perfect|spot on)", t):
            await self.wifi.wifi_join(ssid, "".join(chars))
            return Reply(self._joining_line(ssid), intent="wifi_pass")
        fixed = correct(chars, text)
        if fixed is None:
            return again("Sorry, I didn't get which bit to change. Say something like 'number 3 should be a "
                         "capital D', 'delete the last one', or 'start again'. Or say yes to join.")
        p["chars"], done = fixed
        return again(f"{done}. Now it's: {read_back(p['chars'])}. Is that right?")

    async def tool_set_volume(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        level = a.get("level")
        level = self.volume + int(a.get("change", 0)) if level is None else int(level)
        said, acts = self._set_volume(level, conv)
        return (f"volume {self.volume}" if acts else f"not changed yet, they must say yes first: {said}"), \
            said or "Muted.", acts

    async def tool_switch_voice(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        args = {k: a[k] for k in ("number", "name") if a.get(k)} or {"step": int(a.get("step") or 1)}
        r = self._switch_voice(args)
        return r.text, r.text, []

    async def tool_get_settings(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        from ..tuning import describe
        info = self.insight() if self.insight else ""
        from ..tts import voice_facts
        voice = voice_facts(self.settings, getattr(self, "tts", None))
        return f"How you're doing:\n{info}\n\n{voice}\n\nYour settings:\n{describe(self.settings)}", "", []

    async def tool_change_setting(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        from ..tuning import change
        if a.get("name") == "volume":  # the same way as set_volume, so the danger zone always asks
            return await self._run_tool("set_volume", {"level": int(float(a.get("value", self.volume)))},
                                        conv, ctx)
        changed, note = change(self.settings, a.get("name", ""), a.get("value", ""))
        return note, "", []

    async def tool_wifi(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        return await self._wifi_tool(a, conv)

    async def intent_volume(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        n = it.name
        said, acts = self._set_volume(a["level"] if "level" in a else self.volume + a.get("delta", 0), conv)
        return Reply(said, acts, intent=n, follow_up=not acts)

    async def intent_voice(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        return self._switch_voice(a)
