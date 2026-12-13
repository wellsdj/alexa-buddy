"""How their revising is going (Study Buddy)."""
from __future__ import annotations


class StudySkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "study_progress", "description": "How the user's revising is going in Study Buddy: lessons recorded, "
                                                     "maths skills and their level (1-5), what's strong and weak, what to revise next. "
                                                     "Use for questions like 'how am I doing', 'what's my progress', 'what should I revise'.",
            "parameters": {"type": "object", "properties": {
                "person": {"type": "string", "description": "Only if they name someone else's profile"}}}}},
    ]

    async def _study_progress_any(self, person: str = "") -> str:
        """From Study Buddy online when Buddy is connected to it, else from this Mac."""
        cloud = self.study_cloud() if self.study_cloud else None
        if cloud:
            import httpx
            url, key = cloud
            try:
                async with httpx.AsyncClient(timeout=15) as c:
                    r = await c.get(f"{url.rstrip('/')}/study/api/sync/progress",
                                    params={"name": person or self.settings["user_name"] or ""}, headers={"X-Sync-Key": key})
                if r.status_code == 200:
                    return r.json().get("text", "")
                return f"Study Buddy online didn't answer ({r.status_code})."
            except httpx.HTTPError:
                return "Couldn't reach Study Buddy online right now."
        return self._study_progress(person)

    def _study_progress(self, person: str = "") -> str:
        """A plain summary of someone's revising, for Buddy to talk about."""
        if not self.study:
            return "Study Buddy isn't set up."
        store, practice = self.study
        profiles = store.profiles()
        if not profiles:
            return "Nobody has a Study Buddy profile yet (open Study from Buddy's web page)."
        want = (person or self.settings["user_name"] or "").strip().lower()
        p = (next((x for x in profiles if x["name"].lower() == want), None)
             or next((x for x in profiles if want and x["name"].lower().startswith(want.split()[0])), None)
             or next((x for x in profiles if x["id"] == store.recorder_owner()), None) or profiles[0])
        from ..practice import describe_progress
        lessons = [x for x in store.lessons(p["id"]) if x["status"] == "ready"]
        return describe_progress(p["name"], lessons, practice.progress.summary(p["id"]), practice.progress.recent(p["id"]))

    async def tool_study_progress(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        return await self._study_progress_any(a.get("person", "")), "", []
