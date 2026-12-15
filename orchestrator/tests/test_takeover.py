"""The person grabs the mouse: what is running is dropped, nothing is paused, and they can redirect at once."""
import asyncio

from voice_os.main import Orchestrator

from fakes import frame_meta
from live_fakes import server, tool_call
from test_live_session import ptt, rig, spin  # noqa: F401


async def test_takeover_drops_the_running_task_without_pausing():
    orch = Orchestrator.__new__(Orchestrator)
    orch.paused, orch.live = False, None
    orch.tasks = {"a": asyncio.ensure_future(asyncio.sleep(30))}
    orch.on_user_takeover({"reason": "mouse-move"})
    await asyncio.sleep(0)
    assert orch.tasks["a"].cancelled() and orch.paused is False


async def test_takeover_stops_the_live_turn_until_the_user_speaks_again(rig):
    r = rig(frames=[frame_meta("a"), frame_meta("b"), frame_meta("c")])
    await ptt(r.mgr)
    s = r.conn.sessions[0]
    s.push(server(input_text="open notes"))
    s.push(tool_call("open_app", {"app_name": "Notes"}, id="o1"))
    await spin(80)
    assert r.daemon.names().count("app.open") == 1
    assert ("takeover.arm", {"on": True}) in r.daemon.calls            # a hand on the mouse between two steps counts
    r.orch.on_user_takeover({"reason": "mouse-move"})
    s.push(tool_call("open_app", {"app_name": "Notes"}, id="o2"))      # the model tries again a moment later
    await spin(80)
    assert r.daemon.names().count("app.open") == 1
    refused = [kw for k, kw in s.sent if k == "tool_response"][-1]["function_responses"][0]
    assert refused.id == "o2" and "mouse" in refused.response["error"]
    await ptt(r.mgr)                                                   # the next sentence redirects
    s.push(server(input_text="open notes"))
    s.push(tool_call("open_app", {"app_name": "Notes"}, id="o3"))
    await spin(80)
    assert r.daemon.names().count("app.open") == 2
    s.push(server(turn_complete=True))
    await spin(80)
    assert [p for m, p in r.daemon.calls if m == "takeover.arm"][-1] == {"on": False}
    await r.mgr.close("test")
