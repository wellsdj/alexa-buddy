"""Plan S phase 7b: quieter at night, and put back in the morning."""
from buddy import night


def test_the_night_window_crosses_midnight():
    assert night.is_night(23, 22, 7) and night.is_night(0, 22, 7) and night.is_night(6, 22, 7)
    assert not night.is_night(7, 22, 7) and not night.is_night(12, 22, 7) and not night.is_night(21, 22, 7)
    assert night.is_night(2, 1, 5) and not night.is_night(6, 1, 5) and not night.is_night(3, 4, 4)


def test_a_day_and_a_night():
    v, kept = night.plan(21, 7, -1, 3, 22, 7)
    assert (v, kept) == (7, -1)  # evening: nothing yet
    v, kept = night.plan(22, 7, -1, 3, 22, 7)
    assert (v, kept) == (3, 7)  # night begins: quiet, day volume kept
    assert night.plan(23, 3, 7, 3, 22, 7) == (3, 7)  # nothing more to do
    # Morning: back up one step every half hour, not all at once (22 Dec 2026: the 7:01 reminder shouted).
    v, kept, seen = 3, 7, []
    for minute in range(0, 180):
        v, kept = night.plan(7 + minute // 60, v, kept, 3, 22, 7, minute % 60)
        seen.append(v)
    assert seen[1] == 3 and seen[29] == 3 and seen[30] == 4 and seen[119] == 6 and seen[120] == 7 and kept == -1
    assert night.plan(12, 3, 7, 3, 22, 7) == (7, -1)  # the Mac was off all morning


def test_what_you_set_yourself_is_respected():
    assert night.plan(1, 5, 7, 3, 22, 7) == (5, 7)  # you turned it up in the night: left alone
    assert night.plan(7, 5, 7, 3, 22, 7) == (5, -1)  # and the morning doesn't override that
    assert night.plan(23, 2, -1, 3, 22, 7) == (2, -1)  # already quieter than night level: not raised


def test_it_can_be_switched_off():
    assert night.plan(23, 8, -1, -1, 22, 7) == (8, -1)
    assert night.plan(7, 3, 8, -1, 22, 7) == (3, -1)


def test_through_the_hub(settings, monkeypatch):
    from datetime import datetime
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    settings.update({"volume": 8})
    clock = {"h": 23}
    monkeypatch.setattr(hub.brain, "now", lambda: datetime(2026, 12, 21, clock["h"], 0))
    hub.night_check()
    assert settings["volume"] == 3 and settings["night_saved_volume"] == 8
    clock["h"] = 8
    hub.night_check()
    assert settings["volume"] == 5 and settings["night_saved_volume"] == 8  # an hour in: two steps up, not all at once
    clock["h"] = 12
    hub.night_check()
    assert settings["volume"] == 8 and settings["night_saved_volume"] == -1


def test_a_call_makes_buddy_careful_but_is_not_called_a_video(settings):
    import asyncio
    from buddy import macmedia
    from buddy.wakeguard import Guard
    call = '   pid 411(zoom.us): [0x0001] 00:12:00 PreventUserIdleDisplaySleep named: "Zoom Meeting in progress"\n'
    facetime = '   pid 77(FaceTime): [0x0002] 00:01:10 NoDisplaySleepAssertion named: "FaceTime call"\n'
    idle_chat = '   pid 90(Slack): [0x0003] 03:00:00 PreventUserIdleDisplaySleep named: "Slack is open"\n'
    video = '   pid 8(Google Chrome): [0x0005] 00:05:00 PreventUserIdleDisplaySleep named: "Video Wake Lock"\n'
    assert macmedia.call_in(call) == "zoom.us" and macmedia.call_in(facetime) == "FaceTime"
    assert macmedia.call_in(idle_chat) == "" and macmedia.call_in(video) == ""
    assert macmedia.video_in(call) == ""  # (still not a film)

    async def runner(cmd):
        return 0, call + video
    assert asyncio.run(macmedia.busy_with(runner)) == ("Google Chrome", "zoom.us")
    g = Guard(settings, clock=lambda: 1000.0)
    g.mac_video("zoom.us", call=True)
    m = g.mood()
    assert m.strict and "you're on a call (zoom.us)" in m.why
