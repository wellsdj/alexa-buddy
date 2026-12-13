"""Phone calls through Buddy's own phone line (Twilio): you talk through the desk unit's mic and speaker.

How a call works (Dec 2026):
1. Buddy asks Twilio to ring the number. Twilio is told: "when they answer, open a sound connection to this address".
2. That address has to be reachable from the internet, and the Mac isn't. So a small tunnel program (cloudflared)
   gives the Mac a temporary public address. It leads ONLY to the little listener in this file (port 8011), never
   to Buddy's settings page, and the listener only lets in the one call it is expecting (a long random key).
3. While the call is on, the desk unit's mic goes to the phone and the phone's sound goes to Buddy's speaker.
   Phone sound is 8,000 samples a second in a format called mu-law; Buddy's is 16,000 plain samples, so each
   piece is converted on the way through.
4. Buddy keeps asking Twilio how the call is going, and says if it was busy, not answered, or didn't connect.
Hanging up: press the desk unit's button, say "hey buddy", or the other person hangs up.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import time

import numpy as np

from .twilio_line import LineError

log = logging.getLogger("buddy.calls")

PORT = 8011
TUNNEL_URL = re.compile(r"https://([a-z0-9-]+\.trycloudflare\.com)")
CLOUDFLARED = ("/opt/homebrew/bin/cloudflared", "/usr/local/bin/cloudflared")


# ---------- phone sound <-> Buddy sound ----------
def _ulaw_table() -> np.ndarray:
    u = ~np.arange(256, dtype=np.int32) & 0xFF
    sample = ((((u & 0x0F) << 3) + 0x84) << ((u >> 4) & 7)) - 0x84
    return np.where(u & 0x80, -sample, sample).astype(np.int16)


ULAW = _ulaw_table()


def from_phone(ulaw: bytes) -> np.ndarray:
    """Phone sound (mu-law, 8 kHz) -> Buddy's (16-bit, 16 kHz). Each sample is followed by one half-way to the
    next, which is smooth enough for a phone call."""
    pcm = ULAW[np.frombuffer(ulaw, dtype=np.uint8)].astype(np.int32)
    if not len(pcm):
        return np.zeros(0, np.int16)
    out = np.empty(len(pcm) * 2, np.int32)
    out[0::2] = pcm
    out[1::2] = (pcm + np.append(pcm[1:], pcm[-1])) // 2
    return out.astype(np.int16)


def to_phone(pcm: np.ndarray) -> bytes:
    """Buddy's sound (16-bit, 16 kHz) -> phone sound (mu-law, 8 kHz): pairs of samples are averaged."""
    s = pcm[: len(pcm) - len(pcm) % 2].astype(np.int32)
    s = (s[0::2] + s[1::2]) // 2
    neg = s < 0
    s = np.minimum(np.abs(s), 32635) + 0x84
    exp = np.floor(np.log2(s)).astype(np.int32) - 7
    man = (s >> (exp + 3)) & 0x0F
    return (~((neg.astype(np.int32) << 7) | (exp << 4) | man) & 0xFF).astype(np.uint8).tobytes()


class CallError(Exception):
    """Said to the user as it is."""


class Call:
    def __init__(self, session, name: str, key: str):
        self.session, self.name, self.key = session, name, key
        self.sid = ""
        self.stream_sid = ""
        self.connected = False      # the other phone answered and sound is flowing
        self.over = False
        self.out: asyncio.Queue = asyncio.Queue(maxsize=200)  # mic sound waiting to go to the phone
        self.ws = None
        self.started = time.time()

    def mic(self, pcm: np.ndarray) -> None:
        if self.connected and not self.over:
            try:
                self.out.put_nowait(pcm)
            except asyncio.QueueFull:
                pass  # behind: dropping a little beats a growing delay


# What to say when a call ends without anyone having talked.
ENDINGS = {
    "busy": "{name}'s line is busy.",
    "no-answer": "{name} didn't answer.",
    "failed": "The call to {name} didn't connect. Their phone may be switched off or out of signal.",
    "canceled": "",
    "completed": "The call to {name} ended before you were connected.",
}


class Calls:
    RING_FOR_S = 45  # give up ringing after this
    POLL_S = 1.0

    def __init__(self, hub, line, tunnel=None):
        self.hub, self.line = hub, line
        self._tunnel = tunnel or self._open_tunnel  # swapped in tests: nothing is ever really started there
        self.host = ""
        self.proc = None
        self.server = None
        self.tunnel_at = 0.0
        self.current: Call | None = None
        self._tasks: list[asyncio.Task] = []

    # ---------- the tunnel and the listener ----------
    async def _open_tunnel(self) -> str:
        if self.host and self.proc is not None and self.proc.returncode is None:
            return self.host
        exe = shutil.which("cloudflared") or next((p for p in CLOUDFLARED if os.path.exists(p)), None)
        if not exe:
            raise CallError("I can't make calls yet: the Mac needs a small program called cloudflared. In Terminal, "
                            "run: brew install cloudflared")
        if self.server is None:
            from websockets.asyncio.server import serve
            self.server = await serve(self._stream, "127.0.0.1", PORT)
        self.host = ""
        self.proc = await asyncio.create_subprocess_exec(
            exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{PORT}",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        found = asyncio.Event()

        async def read():
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    return
                m = TUNNEL_URL.search(line.decode("utf-8", "replace"))
                if m and not self.host:
                    self.host, self.tunnel_at = m.group(1), time.time()
                    found.set()
        self._tasks.append(asyncio.create_task(read()))
        try:
            await asyncio.wait_for(found.wait(), 30)
        except asyncio.TimeoutError:
            raise CallError("I couldn't open the connection for the call. Check the internet and try again.")
        log.info("call tunnel open")
        return self.host

    async def warm_up(self) -> None:
        """At start-up, if the phone line is set up: open the tunnel now so the first call isn't slow."""
        try:
            if self.line.ready():
                await self._tunnel()
        except Exception as e:  # noqa: BLE001
            log.info("call tunnel not ready: %s", e)

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self.proc is not None and self.proc.returncode is None:
            self.proc.terminate()
        if self.server is not None:
            self.server.close()

    # ---------- a call ----------
    async def start(self, s, name: str, phone: str) -> None:
        if self.current is not None:
            await self.hub.announce(s, "I'm already on a call.", ready=lambda: {} if self.current else None)
            return
        call = Call(s, name, secrets.token_urlsafe(24))
        self.current = call
        try:
            host = await self._tunnel()
            wait = 6 - (time.time() - self.tunnel_at)
            if wait > 0 and self._tunnel == self._open_tunnel:
                await asyncio.sleep(wait)  # a brand-new address takes a few seconds to work everywhere
            twiml = f'<Response><Connect><Stream url="wss://{host}/call/{call.key}"/></Connect></Response>'
            call.sid = await self.line.call(phone, twiml, self.RING_FOR_S)
        except (CallError, LineError) as e:
            self.current = None
            await self.hub.announce(s, str(e))
            return
        self.hub.record("call", to=name, what="ringing")
        self._tasks.append(asyncio.create_task(self._watch(call)))

    async def _watch(self, call: Call) -> None:
        """Ask Twilio how the call is going until it's over, and say how it ended."""
        try:
            while not call.over:
                await asyncio.sleep(self.POLL_S)
                status = await self.line.call_status(call.sid)
                if status in ENDINGS:
                    was = call.connected
                    await self._end(call)
                    said = "Call ended." if was else ENDINGS[status].format(name=call.name)
                    self.hub.record("call", to=call.name, what=status, talked=was)
                    if said:
                        await self.hub.announce(call.session, said)
                    return
                if not call.connected and time.time() - call.started > self.RING_FOR_S + 40:
                    await self.hang_up()  # e.g. a trial message nobody pressed a key for
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("call watch")
            await self._end(call)

    async def _end(self, call: Call) -> None:
        if call.over:
            return
        call.over = True
        if self.current is call:
            self.current = None
        s = call.session
        if s.call is call:
            s.call = None
            if call.connected:
                await s.call_audio_end()
        if call.ws is not None:
            try:
                await call.ws.close()
            except Exception:  # noqa: BLE001
                pass

    async def hang_up(self) -> bool:
        """You ended it (the button, "hey buddy", or the Stop button on the page)."""
        call = self.current
        if call is None:
            return False
        await self.line.hang_up(call.sid)  # the watcher then sees it's over and says "Call ended."
        return True

    # ---------- the sound connection from Twilio ----------
    async def _stream(self, ws) -> None:
        call = self.current
        path = getattr(getattr(ws, "request", None), "path", "") or ""
        if call is None or not secrets.compare_digest(path, f"/call/{call.key}"):
            log.warning("a connection to the call listener that wasn't the call: refused")
            await ws.close()
            return
        call.ws = ws
        sender = None
        try:
            async for raw in ws:
                msg = json.loads(raw)
                ev = msg.get("event")
                if ev == "start":
                    if msg.get("start", {}).get("callSid") != call.sid:
                        break
                    call.stream_sid = msg["start"].get("streamSid", "")
                    call.session.call = call
                    await call.session.call_audio_start()
                    call.connected = True
                    self.hub.record("call", to=call.name, what="connected")
                    sender = asyncio.create_task(self._send_mic(call, ws))
                elif ev == "media" and call.connected and not call.over:
                    pcm = from_phone(base64.b64decode(msg["media"]["payload"]))
                    await call.session.call_audio(pcm.tobytes())
                elif ev == "stop":
                    break
        except Exception as e:  # noqa: BLE001 - the connection dropping just ends the sound
            log.info("call sound ended: %s", e)
        finally:
            if sender:
                sender.cancel()

    async def _send_mic(self, call: Call, ws) -> None:
        while not call.over:
            pcm = await call.out.get()
            await ws.send(json.dumps({"event": "media", "streamSid": call.stream_sid,
                                      "media": {"payload": base64.b64encode(to_phone(pcm)).decode()}}))
