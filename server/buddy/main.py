"""HTTP + WebSocket server. Run with:  python -m buddy"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import sys
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import soundset, spend
from .audio import pcm_to_wav
from .config import DATA_DIR, SECRET_KEYS, WEB_DIR, Settings
from .hub import Hub, Session
from .memory import CATEGORIES
from .music import MusicError
from .tts import TTSUnavailable

log = logging.getLogger("buddy")
PORT = int(os.environ.get("BUDDY_PORT", "8000"))


def local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class Advertiser:
    """Announces _buddy._tcp on the LAN so the ESP32 can find the server by itself."""

    def __init__(self):
        self.zc = None
        self.info = None

    def start(self, port: int) -> None:
        try:
            from zeroconf import ServiceInfo, Zeroconf
        except ImportError:
            log.info("zeroconf not installed; the ESP32 will need the server's IP address")
            return
        ip = local_ip()
        try:
            self.info = ServiceInfo(
                "_buddy._tcp.local.", "Buddy Server._buddy._tcp.local.",
                addresses=[socket.inet_aton(ip)], port=port,
                properties={"path": "/ws"}, server=f"buddy-{socket.gethostname().split('.')[0]}.local.")
            self.zc = Zeroconf()
            self.zc.register_service(self.info, allow_name_change=True)
            log.info("advertising _buddy._tcp on %s:%d", ip, port)
            import threading
            threading.Thread(target=self._follow_address, args=(ip,), daemon=True).start()
        except Exception as e:  # noqa: BLE001
            log.warning("mDNS advertising failed: %s", e)

    def _follow_address(self, ip: str) -> None:
        """The Mac's address can change (a new Wi-Fi, the router restarting): keep telling the board the
        current one, or it goes looking in the wrong place."""
        import time as _t
        while self.zc:
            _t.sleep(30)
            now = local_ip()
            if now != ip and now != "127.0.0.1" and self.zc and self.info:
                try:
                    self.info.addresses = [socket.inet_aton(now)]
                    self.zc.update_service(self.info)
                    log.info("address changed to %s: told the desk unit", now)
                    ip = now
                except Exception as e:  # noqa: BLE001
                    log.warning("couldn't update the address: %s", e)

    def stop(self) -> None:
        if self.zc:
            try:
                self.zc.unregister_service(self.info)
                self.zc.close()
            except Exception:  # noqa: BLE001
                pass


def _page(title: str, message: str) -> str:
    import html
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><body style='margin:0;min-height:100vh;display:grid;place-items:center;"
            "background:#000;color:#fff;font:17px/1.5 -apple-system,system-ui,sans-serif'><div style='max-width:420px;"
            f"padding:24px'><h1 style='font-size:28px;margin:0 0 10px'>{html.escape(title)}</h1>"
            f"<p style='color:#bbb;margin:0'>{html.escape(message)}</p></div>")


def create_app(settings: Settings | None = None, http=None, claude_http=None, stt=None) -> FastAPI:
    settings = settings or Settings(DATA_DIR)
    hub = Hub(settings, http, claude_http, stt)
    adv = Advertiser()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await hub.start()
        if os.environ.get("BUDDY_NO_MDNS") != "1":
            await asyncio.to_thread(adv.start, PORT)
        ip = local_ip()
        log.info("Buddy is up. Web page: http://localhost:%d  (ESP32 server address: %s port %d)", PORT, ip, PORT)
        yield
        await hub.stop()
        await asyncio.to_thread(adv.stop)

    app = FastAPI(title="Buddy", lifespan=lifespan)
    app.state.hub = hub
    app.state.settings = settings

    def check_token(token: str | None) -> bool:
        need = settings["device_token"]
        return not need or token == need

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            token = request.headers.get("x-buddy-token") or request.query_params.get("token")
            if not check_token(token):
                return JSONResponse({"error": "token required"}, status_code=401)
        return await call_next(request)

    # ---------- websocket ----------
    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        role = ws.query_params.get("role", "ui")
        name = ws.query_params.get("name", role)[:40]
        if role not in ("ui", "device") or not check_token(ws.query_params.get("token")):
            await ws.close(code=4401)
            return
        await ws.accept()
        s = Session(hub, ws, role, name)
        hub.add(s)
        await hub.broadcast_ui({"type": "event", "kind": "sessions"})
        if role == "ui":
            await hub.greet(s)
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    s.feed(msg["bytes"])
                elif msg.get("text"):
                    try:
                        data = json.loads(msg["text"])
                    except json.JSONDecodeError:
                        continue
                    await s.on_message(data)
        except WebSocketDisconnect:
            pass
        except RuntimeError as e:
            log.info("socket closed: %s", e)
        finally:
            hub.remove(s)
            hub.device_left(s)
            hub.record("disconnect", session=s.id, role=s.role)
            await hub.broadcast_ui({"type": "event", "kind": "sessions"})

    @app.post("/api/update")
    async def update_buddy():
        """The Update Buddy button, from the web page: runs the same installer, detached, because it
        stops this server and starts the new version."""
        import subprocess
        log_path = settings.data_dir / "update.log"
        cmd = ("curl -fsSL https://raw.githubusercontent.com/wellsdj/alexa-buddy/main/install.sh | "
               f"BUDDY_NO_BROWSER=1 bash > '{log_path}' 2>&1")
        subprocess.Popen(["/bin/bash", "-c", cmd], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        hub.record("update_started")
        return {"ok": True}

    @app.get("/api/scorecard")
    async def scorecard_api():
        from . import scorecard
        return scorecard.card(settings.data_dir)

    @app.get("/api/selfcheck")
    async def selfcheck_report():
        from dataclasses import asdict
        return asdict(hub.selfcheck.report)

    @app.post("/api/selfcheck")
    async def selfcheck_now():
        from dataclasses import asdict
        return asdict(await hub.run_selfcheck())

    @app.get("/api/releases")
    async def releases_list():
        from . import releases as rel
        from .skills.release import HOME_DIR
        return {"kept": [{"file": r["file"], "at": r["at"], "why": r["why"]} for r in rel.list_releases(HOME_DIR)]}

    @app.post("/api/rollback")
    async def rollback_buddy():
        """Go back to the last kept version (what "hey buddy, go back to the last version" does)."""
        if not hub.rollback():
            raise HTTPException(409, "There's no earlier version kept to go back to.")
        return {"ok": True, "note": "Going back: Buddy restarts in about a minute."}

    # ---------- music: the folder of tracks (music.py) ----------
    @app.post("/api/music/scan")
    async def music_scan():
        """Look in the music folder again, for songs just added."""
        try:
            await hub.music.scan()
        except MusicError as e:
            raise HTTPException(400, str(e)) from e
        return hub.music.status()

    @app.post("/api/music/free")
    async def music_free(request: Request):
        """Download free, legal tracks of one style into the folder (free_music.py)."""
        body = await request.json()
        try:
            count = int(body.get("count") or 25)
        except (TypeError, ValueError):
            count = 25
        return {"said": hub.music.free.start(str(body.get("style") or ""), count), **hub.music.free.status()}

    @app.post("/api/music/open_folder")
    async def music_open_folder():
        """Show the music folder in Finder, on the Mac Buddy runs on."""
        import subprocess
        folder = hub.music.library.folder
        folder.mkdir(parents=True, exist_ok=True)
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)])
        return {"folder": str(folder)}

    # ---------- Study Buddy (its own sign-in: a profile and a PIN) ----------
    from .study import MAX_UPLOAD_BYTES, StudyError
    study = hub.study

    def studying(request: Request) -> dict:
        who = study.who(request.headers.get("x-study-token"))
        if not who:
            raise HTTPException(401, "Sign in again.")
        return who

    def study_call(fn, *a):
        try:
            return fn(*a)
        except StudyError as e:
            raise HTTPException(400, str(e))

    # ---------- Spotify: sign in once so Buddy can choose what plays on its speaker ----------
    def spotify_redirect() -> str:
        return f"http://127.0.0.1:{PORT}/spotify/callback"  # exactly this goes in the Spotify app's Redirect URIs

    def spotify_page(title: str, text: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(_page(title, text), status_code=status)

    @app.get("/spotify/login")
    async def spotify_login():
        from .spotify import SpotifyError
        try:
            return RedirectResponse(hub.music.spotify.control.login_url(spotify_redirect()))
        except SpotifyError as e:
            return spotify_page("Spotify", str(e), 400)

    @app.get("/spotify/callback")
    async def spotify_callback(code: str = "", state: str = "", error: str = ""):
        from .spotify import SpotifyError
        if error or not code:
            return spotify_page("Spotify", f"Spotify didn't connect ({error or 'no code'}). Close this tab and try again.")
        try:
            await hub.music.spotify.control.finish_login(code, state, spotify_redirect())
        except SpotifyError as e:
            return spotify_page("Spotify", str(e), 400)
        asyncio.create_task(hub.music.spotify.control.refresh_taste())  # their top artists and liked songs
        who = hub.music.spotify.control.state.get("account")
        return spotify_page("Spotify connected", f"Connected{' as ' + who if who else ''}. You can close this tab "
                                                 "and ask Buddy to play one of your playlists on Spotify.")

    @app.get("/study")
    async def study_page(request: Request):
        cloud = hub.study_cloud()
        if cloud and request.query_params.get("local") != "1":
            return RedirectResponse(cloud[0])  # Study Buddy lives online now
        return FileResponse(WEB_DIR / "study.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/study/cloud")
    async def study_cloud_status():
        cloud = hub.study_cloud()
        return {"connected": bool(cloud), "url": settings["study_cloud_url"],
                "waiting": len([r for r in hub.study_worker.recordings.all("cloud") if r["status"] == "ready" and not r.get("sent")])}

    @app.post("/api/study/pair")
    async def study_pair(body: dict):
        """Swap the code shown on the Study Buddy website for the key that lets Buddy send recordings."""
        import httpx
        url = (body.get("url") or settings["study_cloud_url"] or "").strip().rstrip("/")
        if not url.startswith("http"):
            raise HTTPException(400, "Type the website address first.")
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.post(f"{url}/study/api/sync/pair", json={"code": body.get("code", "")})
        except httpx.HTTPError:
            raise HTTPException(502, "Couldn't reach the Study Buddy website. Check the address and the internet.")
        if r.status_code != 200:
            try:
                msg = r.json().get("detail")
            except ValueError:
                msg = None
            raise HTTPException(400, msg or f"The website said no ({r.status_code}).")
        settings.update({"study_cloud_url": url})
        settings.set_secret("STUDY_SYNC_KEY", r.json()["key"])
        asyncio.create_task(hub.study_worker.push_waiting())
        return {"ok": True}

    @app.post("/api/study/unpair")
    async def study_unpair():
        settings.set_secret("STUDY_SYNC_KEY", "")
        return {"ok": True}

    @app.get("/study/api/profiles")
    async def study_profiles():
        return {"profiles": study.profiles()}

    @app.post("/study/api/profiles")
    async def study_add_profile(body: dict):
        p = study_call(study.add_profile, body.get("name", ""), str(body.get("pin", "")))
        return {"profile": p, "token": study_call(study.login, p["id"], str(body.get("pin", "")))}

    @app.post("/study/api/login")
    async def study_login(body: dict):
        token = study_call(study.login, body.get("profile", ""), str(body.get("pin", "")))
        return {"token": token, "profile": study.who(token)}

    @app.post("/study/api/logout")
    async def study_logout(request: Request):
        study.logout(request.headers.get("x-study-token", ""))
        return {"ok": True}

    @app.get("/study/api/me")
    async def study_me(request: Request):
        return {"profile": studying(request)}

    @app.post("/study/api/me/delete")
    async def study_delete_me(request: Request, body: dict):
        who = studying(request)
        study_call(study.login, who["id"], str(body.get("pin", "")))  # PIN again, to be sure
        study.remove_profile(who["id"])
        return {"ok": True}

    @app.get("/study/api/lessons")
    async def study_lessons(request: Request):
        return {"lessons": study.lessons(studying(request)["id"])}

    @app.get("/study/api/lessons/{lid}")
    async def study_lesson(request: Request, lid: str):
        lesson = dict(study_call(study.lesson, studying(request)["id"], lid))
        lesson["teacher_can_name"] = bool(lesson.pop("teacher_print", None))  # the voiceprint stays on the Mac
        return lesson

    @app.post("/study/api/lessons/{lid}/teacher")
    async def study_name_teacher(request: Request, lid: str, body: dict):
        """Who the teacher was: Buddy remembers their voice and names them in later lessons."""
        lesson = dict(study_call(hub.study_worker.name_teacher, studying(request)["id"], lid, body.get("name", "")))
        lesson["teacher_can_name"] = bool(lesson.pop("teacher_print", None))
        return lesson

    @app.delete("/study/api/lessons/{lid}")
    async def study_delete_lesson(request: Request, lid: str):
        study_call(study.delete_lesson, studying(request)["id"], lid)
        return {"ok": True}

    @app.post("/study/api/lessons/{lid}/retry")
    async def study_retry(request: Request, lid: str):
        pid = studying(request)["id"]
        lesson = study_call(study.lesson, pid, lid)
        lesson.update(status="waiting", error="", progress=0)
        study.save_lesson(pid, lesson)
        hub.study_worker.add(pid, lid)
        return {"ok": True}

    @app.post("/study/api/lessons/text")
    async def study_add_text(request: Request, body: dict):
        pid = studying(request)["id"]
        text = (body.get("text") or "").strip()
        if len(text.split()) < 15:
            raise HTTPException(400, "Paste a bit more than that: at least a few sentences from the lesson.")
        lesson = study.new_lesson(pid, body.get("subject", ""), body.get("date", ""), body.get("title", ""), "text")
        lesson["transcript"] = text[:120_000]
        study.save_lesson(pid, lesson)
        hub.study_worker.add(pid, lesson["id"])
        return lesson

    @app.get("/study/api/recordings")
    async def study_recordings(request: Request):
        pid = studying(request)["id"]
        from .study import INBOX_FOLDER, find_inbox_folder
        folder = find_inbox_folder()
        return {"recordings": hub.study_worker.recordings.listed(pid),
                "mine": study.recorder_owner() == pid, "folder": str(folder) if folder else "",
                "folder_name": INBOX_FOLDER}

    @app.post("/study/api/recordings/mine")
    async def study_recordings_mine(request: Request):
        study.set_recorder_owner(studying(request)["id"])
        await asyncio.to_thread(hub.study_worker.scan_folder)
        return {"ok": True}

    @app.post("/study/api/recordings/{rid}/use")
    async def study_use_recording(request: Request, rid: str, body: dict):
        pid = studying(request)["id"]
        return study_call(hub.study_worker.lesson_from_recording, pid, rid, (body.get("title") or "").strip()[:80])

    @app.delete("/study/api/recordings/{rid}")
    async def study_delete_recording(request: Request, rid: str):
        study_call(hub.study_worker.recordings.delete, studying(request)["id"], rid)
        return {"ok": True}

    # ---------- Start revising ----------
    from .practice import HELP_PROMPT, SKILLS, match_skills
    from .study import _parse_json
    practice = hub.practice

    def lesson_skills(lesson: dict) -> list[str]:
        skills = [x for x in lesson.get("skills") or [] if x in SKILLS]
        if not skills and lesson.get("status") == "ready":
            text = " ".join([lesson.get("subject", "")] + [t["name"] for t in lesson.get("topics", [])]
                            + [p for n in lesson.get("notes", []) for p in n.get("points", [])])
            if any(w in text.lower() for w in ("math", "algebra", "geometr", "angle", "fraction", "equation", "statistic")):
                skills = match_skills(text)
        return skills

    @app.post("/study/api/revise/start")
    async def revise_start(request: Request, body: dict):
        pid = studying(request)["id"]
        if body.get("lesson") == "all":
            skills = [x["skill"] for x in practice.progress.summary(pid)][:8]
            if not skills:
                raise HTTPException(400, "Revise a lesson first; then you can revise everything together.")
            return practice.start(pid, "all", skills)
        lesson = study_call(study.lesson, pid, body.get("lesson", ""))
        skills = lesson_skills(lesson)
        if not skills:
            return {"cards": True}  # not maths: the lesson's own questions instead
        return practice.start(pid, lesson["id"], skills)

    @app.post("/study/api/revise/answer")
    async def revise_answer(request: Request, body: dict):
        pid = studying(request)["id"]
        try:
            practice.question(body.get("question", ""), pid)
            return practice.answer(body.get("round", ""), body.get("question", ""), body.get("values") or [])
        except (KeyError, ValueError):
            raise HTTPException(400, "That question has expired. Start revising again.")

    @app.post("/study/api/revise/next")
    async def revise_next(request: Request, body: dict):
        studying(request)
        try:
            return practice.next(body.get("round", ""))
        except KeyError:
            raise HTTPException(400, "That round has expired. Start revising again.")

    @app.post("/study/api/revise/help")
    async def revise_help(request: Request, body: dict):
        pid = studying(request)["id"]
        try:
            lv = practice.question(body.get("question", ""), pid)
        except KeyError:
            raise HTTPException(400, "That question has expired.")
        lv.helped = True
        if lv.help_steps is None:
            from .practice import show_answer
            labels = [f.get("label") or "" for f in lv.q.fields]
            answer = ", ".join(f"{l} {show_answer(a)}{f.get('suffix') and ' ' + f['suffix'] or ''}".strip()
                               for l, a, f in zip(labels, lv.q.answers, lv.q.fields))
            try:
                r = await hub.llm.chat([{"role": "user", "content": HELP_PROMPT.format(
                    question=lv.q.text, answer=answer, method=lv.q.method or SKILLS[lv.skill].name)}],
                    tier="fast", json_mode=True, max_tokens=900)
                steps = [str(x).strip() for x in _parse_json(r.content).get("steps", []) if str(x).strip()]
            except Exception as e:  # noqa: BLE001
                log.warning("help failed: %s", e)
                steps = []
            lv.help_steps = steps or [lv.q.method or "Have a look at your notes for this topic, then try again."]
        return {"steps": lv.help_steps}

    @app.get("/study/api/progress")
    async def study_progress(request: Request):
        pid = studying(request)["id"]
        return {"skills": practice.progress.summary(pid), "week": practice.progress.recent(pid)}

    @app.post("/study/api/device/recording")
    async def study_device_recording(request: Request):
        """The pocket Buddy sends a finished recording here when it's back on Wi-Fi (the body is
        the audio file; ?recorded_at= is when it started, in seconds since 1970)."""
        if not check_token(request.headers.get("x-buddy-token") or request.query_params.get("token")):
            raise HTTPException(401, "token required")
        pid = hub.study_worker.owner()
        if not pid:
            raise HTTPException(409, "Nobody is set to receive recordings yet (open Study and choose “Send recordings to me”).")
        import tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkstemp(suffix=".wav", dir=study.dir)[1])
        size = 0
        try:
            with tmp.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(413, "too big")
                    f.write(chunk)
            try:
                at = float(request.query_params.get("recorded_at", "") or time.time())
            except ValueError:
                at = time.time()
            rec = hub.study_worker.add_recording(pid, tmp, at, "pocket", move=True)
        finally:
            tmp.unlink(missing_ok=True)
        return {"ok": True, "id": rec["id"]}

    @app.post("/study/api/lessons/audio")
    async def study_add_audio(request: Request):
        """The recording is the request body itself; details come in the query string."""
        pid = studying(request)["id"]
        q = request.query_params
        lesson = study.new_lesson(pid, q.get("subject", ""), q.get("date", ""), q.get("title", ""), "audio")
        path = study.upload_path(pid, lesson["id"])
        size = 0
        with path.open("wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    f.close()
                    path.unlink(missing_ok=True)
                    study.delete_lesson(pid, lesson["id"])
                    raise HTTPException(413, "That recording is too big (over 400 MB).")
                f.write(chunk)
        if size < 1000:
            path.unlink(missing_ok=True)
            study.delete_lesson(pid, lesson["id"])
            raise HTTPException(400, "That file is empty.")
        hub.study_worker.add(pid, lesson["id"])
        return lesson

    # ---------- pages ----------
    @app.get("/progress")
    async def progress_page():
        return FileResponse(WEB_DIR / "progress.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/progress")
    async def progress_data():
        return hub.brain.progress.public()

    # ---------- Plans B, C, D: the coder (price first, then a Claude Code style build) ----------
    @app.get("/coder")
    async def coder_page():
        return FileResponse(WEB_DIR / "coder.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/code")
    async def code_list():
        b = hub.brain.coder
        jobs = sorted(b.jobs.values(), key=lambda j: -j["created"])[:30]
        return {"jobs": [b.public(j) for j in jobs], "spent_today_gbp": round(b.spent_today_gbp(), 3),
                "budget_gbp": float(hub.settings.get("coding_daily_budget_gbp", 2.0)),
                "projects": sorted(hub.brain.projects.all())}

    @app.get("/api/code/{jid}")
    async def code_job(jid: str, since: int = 0):
        b = hub.brain.coder
        job = b.jobs.get(jid)
        if job is None:
            raise HTTPException(404, "No such job.")
        return {"job": b.public(job), "events": b.events(jid, since), "words": b.status_text(job),
                "price": b.price_words(job) if job["estimate"].get("usd") else "",
                "install_problem": b.install_problem(job, from_web=True) if job["self"] else ""}

    @app.post("/api/code/start")
    async def code_start(body: dict):
        from .jobboard import Refused
        b, brain = hub.brain.coder, hub.brain
        task, project = str(body.get("task") or "").strip(), str(body.get("project") or "")
        if len(task.split()) < 3:
            raise HTTPException(400, "Say a bit more about what to change.")
        where = brain._where(project)
        if isinstance(where, str):
            raise HTTPException(400, where)
        if b.busy():
            raise HTTPException(409, "Already working on a coding job.")
        job = b.create(task, where[0], where[1], is_self=where[2], model=body.get("model") or None)
        if job["estimate"]["kind"] in ("firmware", "setting"):
            job["status"] = "refused"
            b.save(job)
        return {"job": b.public(job), "price": b.price_words(job) if job["estimate"].get("usd") else ""}

    @app.post("/api/code/{jid}/{action}")
    async def code_action(jid: str, action: str, body: dict | None = None):
        """The buttons on the code page. You're at the Mac, so these are your yes (nothing happens without a click)."""
        from .github import GitHubError
        from .jobboard import Refused
        from .llm import LLMError
        b = hub.brain.coder
        job = b.jobs.get(jid)
        if job is None:
            raise HTTPException(404, "No such job.")
        try:
            if action == "plan":
                await b.plan(job)
                return {"ok": True, "said": b.plan_words(job)}
            if action == "build":
                b.start_build(job)
            elif action == "stop":
                b.stop(job)
            elif action == "keep":
                return {"ok": True, "said": await b.keep(job)}
            elif action == "live":
                return {"ok": True, "said": await b.install(job, from_web=bool((body or {}).get("confirm")))}
            elif action == "undo":
                return {"ok": True, "said": await b.undo(job)}
            elif action == "github":
                return {"ok": True, "said": await b.push(job)}
            elif action == "more":
                await b.carry_on(job)
            else:
                raise HTTPException(400, "Unknown action.")
        except (Refused, GitHubError, LLMError) as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True}

    # ---------- Plan A: what woke Buddy, and why (labelled here: "for Buddy" / "wasn't") ----------
    @app.get("/wakes")
    async def wakes_page():
        return FileResponse(WEB_DIR / "wakes.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/wakes")
    async def wakes_list(n: int = 50, all: bool = False):
        items = hub.wakes.recent(max(1, min(n, 400)) if all else 400)
        if not all:  # the ones worth a look: it listened or answered (the plain ignores are counted, not listed)
            items = [e for e in items if e.get("decision") != "ignore"][:max(1, min(n, 200))]
        ignored = sum(1 for e in hub.wakes.recent(400) if e.get("decision") == "ignore")
        from . import forbuddy, wakeguard
        items = [{**e, "clues_text": forbuddy.clues_text(e.get("clues"))} for e in items]
        day_start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        return {"items": items, "ignored_recently": ignored, "mode": hub.guard.status_text(),
                "missed_today": len(hub.wakes.missed(day_start)),
                "strict": hub.guard.mood().strict, "talk": round(hub.guard.talk_fraction(), 2),
                "report": wakeguard.report(hub.wakes.labelled(), float(hub.settings["wake_sure_threshold"])),
                "threshold": {"set": float(hub.settings["wake_sure_threshold"]), "using": round(hub.sure_at(), 2)}}

    @app.post("/api/wakes/{wid}/label")
    async def wakes_label(wid: str, body: dict):
        if not hub.wakes.label(wid, bool(body.get("for_buddy"))):
            raise HTTPException(404, "That one isn't in the log.")
        return {"ok": True}

    @app.post("/api/wakes/mode")
    async def wakes_mode(body: dict):
        if body.get("quiet"):
            hub.guard.quiet_mode(float(body.get("minutes") or 60), "you turned on quiet mode on the website")
        else:
            hub.guard.end_quiet()
        return {"mode": hub.guard.status_text(), "strict": hub.guard.mood().strict}

    # ---------- Plan S 5: the black box ----------
    @app.get("/turns")
    async def turns_page():
        return FileResponse(WEB_DIR / "turns.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/turns")
    async def turns_list(n: int = 60, down: bool = False):
        return {"turns": hub.turns.recent(max(1, min(n, 300)), only_down=down)}

    @app.post("/api/turns/{turn_id}/thumbs")
    async def turns_thumbs(turn_id: str, body: dict):
        try:
            row = hub.turns.thumbs(turn_id, str(body.get("which", "")), str(body.get("note", "")))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        if row is None:
            raise HTTPException(404, "That turn is no longer kept.")
        return {"turn": row}

    # ---------- Plan S 4a: listen to the sound sets and choose one ----------
    @app.get("/sounds")
    async def sounds_page():
        return FileResponse(WEB_DIR / "sounds.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/sound_files")
    async def sound_files():
        return {"sets": soundset.sets(), "cues": list(soundset.CUES), "current": settings["sound_set"]}

    @app.get("/api/sound_files/{name}/{cue}.wav")
    async def sound_file(name: str, cue: str):
        data = soundset.wav(name, cue)
        if not data:
            raise HTTPException(404, "No such sound.")
        return Response(data, media_type="audio/wav")

    # ---------- Plan S 3b: what Buddy misheard and what you meant (delete a pair that's wrong) ----------
    @app.get("/misheard")
    async def misheard_page():
        return FileResponse(WEB_DIR / "misheard.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/misheard")
    async def misheard_list():
        return {"pairs": [{"id": p.id, "heard": p.heard, "meant": p.meant, "count": p.count, "last": p.last}
                          for p in sorted(hub.misheard.pairs, key=lambda p: -p.last)],
                "words": len(hub.vocab.words)}

    @app.delete("/api/misheard/{pid}")
    async def misheard_delete(pid: str):
        if not hub.misheard.delete(pid):
            raise HTTPException(404, "That pair isn't in the list.")
        return {"ok": True}

    @app.get("/")
    async def index():
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.middleware("http")
    async def fresh_pages(request, call_next):
        # Browsers check for a newer copy each time, so an update shows without a hard refresh.
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    # ---------- status & settings ----------
    @app.get("/api/status")
    async def status():
        return hub.status()

    @app.get("/api/spend")
    async def spend_summary():
        """What Buddy's thinking has cost (Buddy's own estimate, not Anthropic's bill)."""
        return spend.get(settings).summary()

    @app.get("/api/board_health")
    async def board_health():
        """The desk unit's memory, CPU and storage headroom, with plain-English warnings (firmware/LIMITS.md)."""
        return hub.board_health()

    @app.post("/api/test_mode")
    async def test_mode(body: dict):
        """{"on": true}: speak with the free voice only (no ElevenLabs credits) until switched off or restarted."""
        return {"test_mode": hub.set_test_mode(bool(body.get("on")))}

    @app.get("/api/settings")
    async def get_settings():
        return {"settings": settings.all(), "keys": settings.secret_status()}

    @app.post("/api/settings")
    async def post_settings(body: dict):
        applied = settings.update(body)
        if {"latitude", "longitude", "timezone"} & applied.keys():
            asyncio.create_task(hub.weather.fetch(force=True))
        return {"applied": applied}

    # ---------- website logins (for Buddy's online jobs; passwords are never sent back) ----------
    @app.get("/api/logins")
    async def get_logins():
        return {"logins": hub.logins.list()}

    @app.post("/api/logins")
    async def post_login(body: dict):
        try:
            site = hub.logins.save(str(body.get("site", "")), str(body.get("username", "")), str(body.get("password", "")))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"saved": site, "logins": hub.logins.list()}

    # ---------- timetable (Week A / Week B photos, read by Claude) ----------
    @app.get("/api/timetable")
    async def get_timetable():
        from .timetable import Timetable
        tt = Timetable(settings.data_dir)
        data = tt.load()
        today = hub.brain.now().date()
        return {**data, "this_week": tt.week_of(today)}

    @app.post("/api/timetable/photo")
    async def timetable_photo(body: dict):
        """{week: "A"|"B", image: base64, type: "image/jpeg"}"""
        import base64
        from .timetable import Timetable, read_photo
        week = str(body.get("week", "")).upper()
        if week not in ("A", "B"):
            raise HTTPException(400, "Week A or week B?")
        try:
            days = await read_photo(hub.llm, base64.b64decode(body.get("image", "")),
                                    str(body.get("type") or "image/jpeg"), week)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"Couldn't read that photo: {e}") from e
        Timetable(settings.data_dir).set_week(week, days)
        return {"week": week, "days": days}

    @app.post("/api/timetable/this_week")
    async def timetable_this_week(body: dict):
        from .timetable import Timetable
        try:
            week = Timetable(settings.data_dir).set_this_week(str(body.get("week", "")), hub.brain.now().date())
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"this_week": week}

    @app.get("/api/accounts")
    async def get_accounts():
        return {"accounts": hub.logins.account_list(passwords=True)}  # your own page, on your own Mac

    @app.post("/api/accounts")
    async def post_account(body: dict):
        try:
            label = hub.logins.save_account(str(body.get("label", "")), str(body.get("email", "")),
                                            str(body.get("password", "")))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"saved": label, "accounts": hub.logins.account_list(passwords=True)}

    @app.delete("/api/accounts/{label}")
    async def delete_account(label: str):
        hub.logins.remove_account(label)
        return {"accounts": hub.logins.account_list(passwords=True)}

    @app.post("/api/usb_setup")
    async def usb_setup(body: dict):
        """Set up the desk unit through its USB cable: Wi-Fi and this Mac's address, no hotspot."""
        from .usb_setup import send_setup
        port = PORT
        return await asyncio.to_thread(send_setup, str(body.get("ssid", "")).strip(), str(body.get("password", "")),
                                       port)

    @app.post("/api/usb_log")
    async def usb_log():
        """Restarts the desk unit through its USB cable and returns what it prints while starting."""
        from .usb_setup import read_log
        return await asyncio.to_thread(read_log)

    @app.post("/api/sd_test")
    async def sd_test():
        """Tests the desk unit's SD card reader, one wire and step at a time."""
        return await hub.sd_test()

    @app.post("/api/browser/open")
    async def open_browser(body: dict | None = None):
        """Opens Buddy's home or school browser on the Mac at Google's sign-in page, to sign in once."""
        which = "school" if (body or {}).get("which") == "school" else "home"
        try:
            await hub.online.browsers[which].open_for_you()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f"Couldn't open the browser: {e}") from e
        return {"ok": True, "chrome": hub.online.browsers[which].chrome, "which": which}

    @app.delete("/api/logins/{site}")
    async def delete_login(site: str):
        hub.logins.remove(site)
        return {"logins": hub.logins.list()}

    @app.post("/api/secrets")
    async def post_secret(body: dict):
        name = body.get("name")
        if name not in SECRET_KEYS:
            raise HTTPException(400, "unknown key")
        value = (body.get("value") or "").strip()
        settings.set_secret(name, value)
        if name in ("STUDY_SYNC_KEY", "GMAIL_APP_PASSWORD", "TWILIO_AUTH_TOKEN"):
            code, message = (200 if value else None), ("Saved." if value else "Removed.")
        elif name == "GOOGLE_MAPS_KEY":
            ok, message = (await hub.brain.places.check()) if value else (False, "Google Maps key removed. Places come from a web search.")
            code = 200 if ok else None
        elif name == "GROQ_API_KEY":
            code, message = (await hub.groq.check()) if value else (None, "Groq key removed. Small jobs go to Claude.")
        elif name == "ANTHROPIC_API_KEY":
            code, message = (await hub.llm.check()) if value else (
                None, "Claude key removed. Buddy can't answer questions until you add one.")
        else:
            hub.tts.eleven.blocked_until = 0
            quota = await hub.tts.eleven.refresh_quota()
            code = getattr(hub.tts.eleven, "quota_status", None)
            if not value:
                message = "ElevenLabs key removed. Buddy will use the offline voice."
            elif code == 200:
                left = (quota["limit"] - quota["used"]) if quota and quota.get("limit") else None
                message = "ElevenLabs key works." + (f" {left:,} characters left this month." if left is not None else "")
            elif code in (401, 403):
                message = ("Key saved, but ElevenLabs wouldn't confirm it. If Buddy's voice sounds robotic, "
                           "make a new key with Text to Speech access turned on.")
            else:
                message = "Key saved, but ElevenLabs couldn't be reached to check it."
        return {"keys": settings.secret_status(), "check": {"ok": code == 200, "message": message}}

    @app.get("/api/timings")
    async def timings(last: int = 10):
        """How long the last spoken turns took, stage by stage (open it in the browser)."""
        from .timing import report
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse(report(settings.data_dir / "timings.jsonl", max(1, min(last, 200))))

    @app.get("/api/speed")
    async def speed(last: int = 20):
        """Recent spoken turns for the Speed tab: how long from the end of your speech to Buddy's voice."""
        from .timing import recent
        return {"turns": recent(settings.data_dir / "timings.jsonl", max(1, min(last, 100))),
                "on": bool(settings["timing_log"])}

    @app.get("/api/log")
    async def get_log():
        return list(hub.log)

    @app.get("/api/models")
    async def models():
        return hub.llm_status()

    # ---------- alarms ----------
    @app.get("/api/alarms")
    async def list_alarms():
        return hub.alarms.to_api()

    @app.post("/api/alarms")
    async def add_alarm(body: dict):
        kind = body.get("kind", "alarm")
        try:
            if kind == "timer":
                a = hub.alarms.add_timer(int(body["seconds"]), body.get("label", ""))
            elif kind == "reminder" and body.get("seconds"):
                a = hub.alarms.add_reminder_in(int(body["seconds"]), body.get("label", ""))
            else:
                a = hub.alarms.add_alarm(body["time"], body.get("repeat") or None, body.get("label", ""),
                                         body.get("date") or None, kind=kind)
        except (KeyError, ValueError) as e:
            raise HTTPException(400, f"bad alarm: {e}")
        return {"alarm": a.id, "confirm": hub.alarms.confirm_text(a)}

    @app.patch("/api/alarms/{alarm_id}")
    async def patch_alarm(alarm_id: str, body: dict):
        a = hub.alarms.set_enabled(alarm_id, bool(body.get("enabled", True)))
        if not a:
            raise HTTPException(404)
        return {"ok": True}

    @app.delete("/api/alarms/{alarm_id}")
    async def delete_alarm(alarm_id: str):
        if not hub.alarms.cancel(alarm_id):
            raise HTTPException(404)
        return {"ok": True}

    # ---------- memory ----------
    @app.get("/api/memory")
    async def list_memory():
        from dataclasses import asdict
        return {"items": [asdict(m) for m in hub.memory.list()], "status": hub.memory_mgr.last_status,
                "categories": CATEGORIES}

    @app.post("/api/memory")
    async def add_memory(body: dict):
        text = (body.get("text") or "").strip()
        if not text:
            raise HTTPException(400, "empty")
        m, created = hub.memory.add(text, body.get("category", "other"), pinned=bool(body.get("pinned", True)),
                                    source="user")
        if not body.get("category"):
            # Typed in: Haiku sorts it into its category (and spots an email or number for Contacts).
            asyncio.create_task(hub.memory_mgr.sort([m.id]))
        return {"id": m.id, "created": created}

    # ---------- contacts (who Buddy can email, text or call) ----------
    @app.get("/api/contacts")
    async def list_contacts():
        from dataclasses import asdict
        return {"contacts": [asdict(c) for c in hub.contacts.list()],
                "email_address": settings["email_address"],
                "gmail_password_set": bool(settings.secret("GMAIL_APP_PASSWORD")),
                "twilio_account_sid": settings["twilio_account_sid"], "twilio_number": settings["twilio_number"],
                "twilio_token_set": bool(settings.secret("TWILIO_AUTH_TOKEN")), "twilio_ready": hub.line.ready()}

    @app.post("/api/contacts")
    async def save_contact(body: dict):
        try:
            hub.contacts.upsert(body)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return await list_contacts()

    @app.delete("/api/contacts/{cid}")
    async def delete_contact(cid: int):
        if not hub.contacts.delete(cid):
            raise HTTPException(404)
        return await list_contacts()

    @app.patch("/api/memory/{mid}")
    async def edit_memory(mid: int, body: dict):
        m = hub.memory.update(mid, body.get("text"), body.get("category"), body.get("pinned"))
        if not m:
            raise HTTPException(404)
        return {"ok": True}

    @app.delete("/api/memory/{mid}")
    async def delete_memory(mid: int):
        if not hub.memory.delete([mid]):
            raise HTTPException(404)
        return {"ok": True}

    @app.post("/api/memory/compact")
    async def compact_memory():
        return await hub.memory_mgr.compact(force=True)

    @app.post("/api/memory/learn-now")
    async def learn_now():
        transcript, hub.conv.transcript = hub.conv.transcript, []
        return await hub.memory_mgr.learn_from(transcript)

    # ---------- your voice (voice recognition) ----------
    @app.get("/api/voiceid")
    async def voiceid_status():
        return hub.voiceid.status(float(settings["voice_trust_seconds"]))

    @app.post("/api/voiceid/install")
    async def voiceid_install():
        if not hub.voiceid.installed() and not hub.voiceid.installing:
            async def run():
                try:
                    await asyncio.to_thread(hub.voiceid.install)
                except Exception as e:  # noqa: BLE001 - shown on the page via status()
                    log.warning("voice model download failed: %s", e)
            asyncio.create_task(run())
            hub.voiceid.installing = True
        return hub.voiceid.status(float(settings["voice_trust_seconds"]))

    @app.post("/api/voiceid/upload")
    async def voiceid_upload(request: Request):
        """A recording of one person talking (the request body). It's turned into a voiceprint and
        then deleted: the recording itself isn't kept."""
        from .study import AUDIO_EXT, StudyError, read_audio
        from .voiceid import VoiceIDError
        name = request.query_params.get("name", "")
        if not hub.voiceid.installed():
            raise HTTPException(409, "Download the voice model first.")
        import tempfile
        from pathlib import Path
        ext = Path(request.query_params.get("file", "")).suffix.lower()
        tmp = Path(tempfile.mkstemp(suffix=ext if ext in AUDIO_EXT else ".m4a", dir=settings.data_dir)[1])
        size = 0
        try:
            with tmp.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > 200 * 1024 * 1024:
                        raise HTTPException(413, "That recording is too big (over 200 MB).")
                    f.write(chunk)
            if size < 1000:
                raise HTTPException(400, "That file is empty.")
            try:
                audio = await asyncio.to_thread(read_audio, tmp)
                result = await asyncio.to_thread(hub.voiceid.add_audio, name, audio, "uploaded recording")
            except (StudyError, VoiceIDError) as e:
                raise HTTPException(400, str(e)) from e
        finally:
            tmp.unlink(missing_ok=True)
        hub.record("voice_added", name=result["name"], seconds=result["seconds"], source="upload")
        return result

    @app.delete("/api/voiceid/{name}")
    async def voiceid_delete(name: str):
        if not hub.voiceid.remove(name):
            raise HTTPException(404, "No saved voice with that name.")
        return hub.voiceid.status(float(settings["voice_trust_seconds"]))

    # ---------- weather ----------
    @app.get("/api/weather")
    async def weather(day: str = "today"):
        data = await hub.weather.fetch()
        if not data:
            raise HTTPException(503, hub.weather.last_error or "weather unavailable")
        out = hub.weather.summarize(data, day)
        out["daily"] = data.get("daily")
        out["hourly"] = {k: v[:48] for k, v in data.get("hourly", {}).items()}
        return out

    @app.get("/api/geocode")
    async def geocode(q: str):
        try:
            return await hub.weather.geocode(q)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, str(e))

    # ---------- voice ----------
    @app.post("/api/say")
    async def say(body: dict):
        text = (body.get("text") or "").strip()
        targets = [s for s in hub.sessions.values() if body.get("session") in (None, s.id)]
        for s in targets:
            asyncio.create_task(hub.announce(s, text, "(typed on the web page for me to say)"))
        return {"sent_to": [s.id for s in targets]}

    @app.post("/api/tts/preview")
    async def tts_preview(body: dict):
        text = (body.get("text") or "Hello! I'm Buddy. This is how I sound.")[:300]
        pcm = bytearray()
        try:
            async for chunk in hub.tts.stream(text):
                pcm += chunk
        except TTSUnavailable as e:
            raise HTTPException(503, str(e))
        return Response(pcm_to_wav(bytes(pcm)), media_type="audio/wav",
                        headers={"X-Engine": hub.tts.last_engine})

    return app
