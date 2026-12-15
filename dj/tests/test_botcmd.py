"""run_botcmd: a Together host's relayed bot command -> BotController calls."""
import logging

import pytest

from dj.bot import run_botcmd


class FakeController:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def _call(self, *call):
        self.calls.append(call)
        if self.fail:
            raise RuntimeError("controller blew up")

    async def start(self, room=None, channel=None):
        self._call("start", room, channel)
        return True

    async def silence(self):
        self._call("silence")
        return True

    def set_volume(self, percent):
        self._call("volume", percent)

    def set_muted(self, muted):
        self._call("mute", muted)


@pytest.mark.parametrize("frame, call", [
    ({"type": "botcmd", "botAction": "start"}, ("start", "ABC234", None)),
    ({"type": "botcmd", "botAction": "stop"}, ("silence",)),
    ({"type": "botcmd", "botAction": "volume", "percent": 40}, ("volume", 40)),
    ({"type": "botcmd", "botAction": "volume", "percent": 0}, ("volume", 0)),
    ({"type": "botcmd", "botAction": "mute", "muted": True}, ("mute", True)),
    ({"type": "botcmd", "botAction": "mute", "muted": False}, ("mute", False)),
])
async def test_commands_map_to_the_controller(frame, call):
    c = FakeController()
    await run_botcmd(c, "ABC234", frame)
    assert c.calls == [call]


@pytest.mark.parametrize("frame", [
    {"type": "botcmd", "botAction": "dance"},
    {"type": "botcmd"},
    {"type": "botcmd", "botAction": ["start"]},
    {"type": "botcmd", "botAction": "volume"},
    {"type": "botcmd", "botAction": "volume", "percent": "50"},
    {"type": "botcmd", "botAction": "volume", "percent": True},
    {"type": "botcmd", "botAction": "mute"},
    {"type": "botcmd", "botAction": "mute", "muted": "true"},
])
async def test_unknown_or_malformed_commands_are_ignored(frame):
    c = FakeController()
    await run_botcmd(c, "ABC234", frame)
    assert c.calls == []


@pytest.mark.parametrize("action", ["start", "stop", "volume", "mute"])
async def test_a_raising_controller_never_raises(action):
    c = FakeController(fail=True)
    await run_botcmd(c, "ABC234", {"type": "botcmd", "botAction": action, "percent": 10, "muted": True})
    assert len(c.calls) == 1


async def test_one_info_line_naming_only_the_action(caplog):
    caplog.set_level(logging.INFO)
    await run_botcmd(FakeController(), "ABC234", {"type": "botcmd", "botAction": "start", "secret": "x"})
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert lines == ["botcmd start"]


# ---- against the real controller: stop only silences, the Together session stays attached ---------------------------
async def test_botcmd_stop_silences_but_keeps_the_session_and_voice_and_start_resumes_it():
    from tests.test_control import ROOM, START, Env
    e = Env()
    await e.ctl.handle(START)
    await e.room_plays()
    f, pipe = e.rig.f, e.rig.f.pipe
    await run_botcmd(e.ctl, ROOM, {"type": "botcmd", "botAction": "stop"})
    assert e.detached == 0 and e.ctl.follower is f and e.ctl.room == ROOM      # session still attached
    assert f.active is False and pipe.stopped and f.pipe is None and not e.ctl.following
    assert e.voice.connected and e.voice.leaves == 0
    await run_botcmd(e.ctl, ROOM, {"type": "botcmd", "botAction": "start"})
    assert e.attached == [ROOM] and len(e.rigs) == 1 and e.detached == 0         # same follower reused
    assert e.ctl.follower is f and f.active is True and e.ctl.following
    assert len(e.rig.spawned) == 2 and not e.rig.spawned[-1].stopped             # audio resumed


async def test_botcmd_stop_without_a_follower_is_harmless():
    from tests.test_control import ROOM, Env
    e = Env()
    await run_botcmd(e.ctl, ROOM, {"type": "botcmd", "botAction": "stop"})
    assert e.detached == 0 and e.ctl.follower is None and not e.ctl.following


async def test_slash_leave_after_botcmd_stop_still_detaches_and_leaves_voice():
    from tests.test_control import ROOM, START, Env
    e = Env()
    await e.ctl.handle(START)
    await run_botcmd(e.ctl, ROOM, {"type": "botcmd", "botAction": "stop"})
    assert await e.ctl.leave() is True                                         # still in voice, so leave did something
    assert e.detached == 1 and e.ctl.follower is None and e.ctl.room is None
    assert e.voice.leaves == 1 and e.ctl.target is None
