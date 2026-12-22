"""Buddy's skills: one file each. A skill is a mixin of Brain with its tool definitions (TOOLS), a tool_<name> for
each and an intent_<name> for each quick command it handles. A skill that breaks says so; the others carry on."""
from __future__ import annotations

import logging

from .alarms import AlarmSkill
from .music import MusicSkill
from .weather import WeatherSkill
from .memory import MemorySkill
from .messaging import MessagingSkill
from .web import WebSkill
from .school import SchoolSkill
from .study import StudySkill
from .kitchen import KitchenSkill
from .device import DeviceSkill
from .chat import ChatSkill
from .repeat import RepeatSkill
from .checkup import CheckupSkill
from .ainews import AiNewsSkill
from .jobs import JobsSkill
from .skillbook import SkillbookSkill
from .progress import ProgressSkill
from .moments import MomentsSkill
from .opening import OpeningSkill
from .wakes import WakesSkill
from .projects import ProjectsSkill
from .coding import CodingSkill
from .inbox import InboxSkill
from .travel import TravelSkill
from .convert import ConvertSkill
from .scifi import SCIFI_TOOLS, SciFiSkill
from .about import AboutSkill
from .release import ReleaseSkill
from ..llm import LLMError
from .base import Reply

log = logging.getLogger("buddy.brain")

ALL = (AlarmSkill, MusicSkill, WeatherSkill, MemorySkill, MessagingSkill, WebSkill, SchoolSkill, StudySkill, KitchenSkill, DeviceSkill, ChatSkill, RepeatSkill, CheckupSkill, AiNewsSkill, JobsSkill, SkillbookSkill, ProgressSkill, MomentsSkill, OpeningSkill, WakesSkill, ProjectsSkill, CodingSkill, InboxSkill, TravelSkill, ConvertSkill, SciFiSkill, AboutSkill, ReleaseSkill)
_ORDER = ("set_alarm", "set_timer", "set_reminder", "contact_someone", "schedule_check", "list_alarms", "change_alarm", "cancel_alarm", "get_weather", "remember", "forget", "update_memory", "clear_memory", "set_volume", "music", "go_quiet", "drop_topic", "get_settings", "change_setting", "wifi", "switch_voice", "study_progress", "go_online", "save_account", "timetable", "notes", "cooking", "school", "online_job", "web_search", "think_harder", "past_chats", "checkup", "in_background", "plan_day", "mac", "job", "skill", "progress", "project", "code", "github", "files", "journey", "stocks", "convert", "about_me", "choose_model")  # the order Claude sees them in (kept steady for caching)
_BY_NAME = {t["function"]["name"]: t for skill in ALL for t in skill.TOOLS}
TOOLS = [_BY_NAME[n] for n in _ORDER]


class Skills(AlarmSkill, MusicSkill, WeatherSkill, MemorySkill, MessagingSkill, WebSkill, SchoolSkill, StudySkill, KitchenSkill, DeviceSkill, ChatSkill, RepeatSkill, CheckupSkill, AiNewsSkill, JobsSkill, SkillbookSkill, ProgressSkill, MomentsSkill, OpeningSkill, WakesSkill, ProjectsSkill, CodingSkill, InboxSkill, TravelSkill, ConvertSkill, SciFiSkill, AboutSkill, ReleaseSkill):
    async def _run_tool(self, name: str, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        """Returns (result for the model, spoken confirmation or '', device actions)."""
        ctx.setdefault("tools", []).append(name)
        handler = getattr(self, f"tool_{name}", None)
        if handler is None:
            return f"error: unknown tool {name}", "", []
        try:
            return await handler(a, conv, ctx)
        except (KeyError, ValueError, TypeError) as e:
            return f"error: {e}", "", []
        except LLMError:
            raise
        except Exception as e:  # noqa: BLE001 - one broken skill mustn't take the whole answer down
            log.exception("skill failed: %s", name)
            return f"error: {name} isn't working just now ({type(e).__name__})", "", []

    async def _intent(self, it, conv, ctx: dict):
        handler = getattr(self, f"intent_{it.name}", None)
        if handler is None:
            return None
        try:
            return await handler(it, conv, ctx)
        except LLMError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("skill failed: %s", it.name)
            return Reply("Sorry, that part of me isn't working just now.", intent=it.name)
